"""MySQL 数据库实现（含线程安全连接池、幂等迁移与原子事务控制）"""
import logging
import os
import queue
from datetime import datetime, timedelta
from typing import Dict, List, Optional

import pymysql
from dotenv import load_dotenv
from pymysql.cursors import DictCursor

# 使用模块所在目录加载 .env，避免因工作目录不同导致配置读取失败
_BASE_DIR = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(_BASE_DIR, ".env"))

logger = logging.getLogger(__name__)


class _PooledConnection:
    """连接池包装器：调用 close() 时归还连接到池中而非直接断开 TCP"""

    def __init__(self, raw_conn: pymysql.connections.Connection, pool: "queue.LifoQueue"):
        self._conn = raw_conn
        self._pool = pool
        self._closed = False

    def __getattr__(self, item):
        return getattr(self._conn, item)

    def close(self):
        if self._closed:
            return
        self._closed = True
        try:
            self._conn.rollback()
            self._pool.put_nowait(self._conn)
        except queue.Full:
            try:
                self._conn.close()
            except Exception:
                pass
        except Exception:
            try:
                self._conn.close()
            except Exception:
                pass


class MySQLDatabase:
    """MySQL 数据库管理类"""

    def __init__(self):
        """初始化数据库连接与连接池"""
        self.config = {
            "host": os.getenv("MYSQL_HOST", "127.0.0.1"),
            "port": int(os.getenv("MYSQL_PORT", 3306)),
            "user": os.getenv("MYSQL_USER", "tgbot_user"),
            "password": os.getenv("MYSQL_PASSWORD", ""),
            "database": os.getenv("MYSQL_DATABASE", "tgbot_verify"),
            "charset": "utf8mb4",
            "autocommit": False,
            "connect_timeout": 10,
            "read_timeout": 30,
            "write_timeout": 30,
        }
        pool_size = int(os.getenv("MYSQL_POOL_SIZE", "16"))
        self._pool: "queue.LifoQueue" = queue.LifoQueue(maxsize=max(4, pool_size))
        logger.info(
            "MySQL 数据库初始化: %s@%s/%s (pool=%s)",
            self.config["user"],
            self.config["host"],
            self.config["database"],
            pool_size,
        )
        self.init_database()

    def get_connection(self) -> _PooledConnection:
        """从连接池获取健康连接，不可用时自动重连"""
        while True:
            try:
                raw_conn = self._pool.get_nowait()
            except queue.Empty:
                raw_conn = pymysql.connect(**self.config)
                return _PooledConnection(raw_conn, self._pool)

            try:
                raw_conn.ping(reconnect=True)
                return _PooledConnection(raw_conn, self._pool)
            except Exception:
                try:
                    raw_conn.close()
                except Exception:
                    pass

    def ping(self) -> bool:
        """健康检查"""
        conn = None
        try:
            conn = self.get_connection()
            with conn.cursor() as cur:
                cur.execute("SELECT 1")
                cur.fetchone()
            return True
        except Exception as e:
            logger.error("MySQL 健康检查失败: %s", e)
            return False
        finally:
            if conn:
                conn.close()

    def init_database(self):
        """初始化数据库表结构并执行幂等字段迁移"""
        conn = self.get_connection()
        cursor = conn.cursor()

        try:
            # 用户表
            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS users (
                    user_id BIGINT PRIMARY KEY,
                    username VARCHAR(255),
                    full_name VARCHAR(255),
                    balance INT DEFAULT 1,
                    is_blocked TINYINT(1) DEFAULT 0,
                    invited_by BIGINT,
                    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                    last_checkin DATETIME NULL,
                    INDEX idx_username (username),
                    INDEX idx_invited_by (invited_by)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
                """
            )

            # 邀请记录表
            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS invitations (
                    id INT AUTO_INCREMENT PRIMARY KEY,
                    inviter_id BIGINT NOT NULL,
                    invitee_id BIGINT NOT NULL,
                    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                    INDEX idx_inviter (inviter_id),
                    INDEX idx_invitee (invitee_id),
                    FOREIGN KEY (inviter_id) REFERENCES users(user_id),
                    FOREIGN KEY (invitee_id) REFERENCES users(user_id)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
                """
            )

            # 验证记录表（user_id 允许为 NULL，兼容网页端匿名卡密核销审计）
            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS verifications (
                    id INT AUTO_INCREMENT PRIMARY KEY,
                    user_id BIGINT NULL,
                    verification_type VARCHAR(50) NOT NULL,
                    verification_url TEXT,
                    verification_id VARCHAR(255),
                    status VARCHAR(50) NOT NULL,
                    result TEXT,
                    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                    INDEX idx_user_id (user_id),
                    INDEX idx_type (verification_type),
                    INDEX idx_created (created_at),
                    FOREIGN KEY (user_id) REFERENCES users(user_id)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
                """
            )

            # 卡密表（新增 service_type 绑定认证服务，NULL 表示通用卡密）
            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS card_keys (
                    id INT AUTO_INCREMENT PRIMARY KEY,
                    key_code VARCHAR(100) UNIQUE NOT NULL,
                    service_type VARCHAR(50) NULL DEFAULT NULL,
                    balance INT NOT NULL,
                    max_uses INT DEFAULT 1,
                    current_uses INT DEFAULT 0,
                    expire_at DATETIME NULL,
                    created_by BIGINT,
                    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                    INDEX idx_key_code (key_code),
                    INDEX idx_service_type (service_type),
                    INDEX idx_created_by (created_by)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
                """
            )

            # 卡密使用记录
            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS card_key_usage (
                    id INT AUTO_INCREMENT PRIMARY KEY,
                    key_code VARCHAR(100) NOT NULL,
                    user_id BIGINT NOT NULL,
                    used_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                    INDEX idx_key_code (key_code),
                    INDEX idx_user_id (user_id)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
                """
            )

            # 幂等迁移 1：旧表补充 card_keys.service_type 字段
            cursor.execute("SHOW COLUMNS FROM card_keys LIKE 'service_type'")
            if not cursor.fetchone():
                cursor.execute(
                    "ALTER TABLE card_keys "
                    "ADD COLUMN service_type VARCHAR(50) NULL DEFAULT NULL AFTER key_code, "
                    "ADD INDEX idx_service_type (service_type)"
                )
                logger.info("已自动迁移 card_keys.service_type 字段")

            # 幂等迁移 2：确保 verifications.user_id 允许 NULL（网页端认证记录无 TG user_id）
            cursor.execute("SHOW COLUMNS FROM verifications LIKE 'user_id'")
            col_info = cursor.fetchone()
            if col_info and len(col_info) >= 3 and str(col_info[2]).upper() == "NO":
                cursor.execute("ALTER TABLE verifications MODIFY COLUMN user_id BIGINT NULL")
                logger.info("已自动迁移 verifications.user_id 为可空字段")

            conn.commit()
            logger.info("MySQL 数据库表初始化完成")

        except Exception as e:
            logger.error("初始化数据库失败: %s", e)
            conn.rollback()
            raise
        finally:
            cursor.close()
            conn.close()

    def create_user(
        self, user_id: int, username: str, full_name: str, invited_by: Optional[int] = None
    ) -> bool:
        """创建新用户"""
        conn = self.get_connection()
        cursor = conn.cursor()

        try:
            cursor.execute(
                """
                INSERT INTO users (user_id, username, full_name, invited_by, created_at)
                VALUES (%s, %s, %s, %s, NOW())
                """,
                (user_id, username, full_name, invited_by),
            )

            if invited_by:
                cursor.execute(
                    """
                    INSERT INTO invitations (inviter_id, invitee_id, created_at)
                    VALUES (%s, %s, NOW())
                    """,
                    (invited_by, user_id),
                )

            conn.commit()
            return True

        except pymysql.err.IntegrityError:
            conn.rollback()
            return False
        except Exception as e:
            logger.error("创建用户失败: %s", e)
            conn.rollback()
            return False
        finally:
            cursor.close()
            conn.close()

    def get_user(self, user_id: int) -> Optional[Dict]:
        """获取用户信息"""
        conn = self.get_connection()
        cursor = conn.cursor(DictCursor)

        try:
            cursor.execute("SELECT * FROM users WHERE user_id = %s", (user_id,))
            row = cursor.fetchone()

            if row:
                result = dict(row)
                if result.get("created_at"):
                    result["created_at"] = result["created_at"].isoformat()
                if result.get("last_checkin"):
                    result["last_checkin"] = result["last_checkin"].isoformat()
                return result
            return None

        finally:
            cursor.close()
            conn.close()

    def user_exists(self, user_id: int) -> bool:
        """检查用户是否存在"""
        return self.get_user(user_id) is not None

    def is_user_blocked(self, user_id: int) -> bool:
        """检查用户是否被拉黑"""
        user = self.get_user(user_id)
        return bool(user and user["is_blocked"] == 1)

    def block_user(self, user_id: int) -> bool:
        """拉黑用户"""
        conn = self.get_connection()
        cursor = conn.cursor()

        try:
            cursor.execute("UPDATE users SET is_blocked = 1 WHERE user_id = %s", (user_id,))
            conn.commit()
            return True
        except Exception as e:
            logger.error("拉黑用户失败: %s", e)
            conn.rollback()
            return False
        finally:
            cursor.close()
            conn.close()

    def unblock_user(self, user_id: int) -> bool:
        """取消拉黑用户"""
        conn = self.get_connection()
        cursor = conn.cursor()

        try:
            cursor.execute("UPDATE users SET is_blocked = 0 WHERE user_id = %s", (user_id,))
            conn.commit()
            return True
        except Exception as e:
            logger.error("取消拉黑失败: %s", e)
            conn.rollback()
            return False
        finally:
            cursor.close()
            conn.close()

    def get_blacklist(self) -> List[Dict]:
        """获取黑名单列表"""
        conn = self.get_connection()
        cursor = conn.cursor(DictCursor)

        try:
            cursor.execute("SELECT * FROM users WHERE is_blocked = 1")
            return list(cursor.fetchall())
        finally:
            cursor.close()
            conn.close()

    def add_balance(self, user_id: int, amount: int) -> bool:
        """增加用户积分"""
        conn = self.get_connection()
        cursor = conn.cursor()

        try:
            cursor.execute(
                "UPDATE users SET balance = balance + %s WHERE user_id = %s",
                (amount, user_id),
            )
            conn.commit()
            return cursor.rowcount > 0
        except Exception as e:
            logger.error("增加积分失败: %s", e)
            conn.rollback()
            return False
        finally:
            cursor.close()
            conn.close()

    def deduct_balance(self, user_id: int, amount: int) -> bool:
        """原子扣除用户积分，防止并发刷成负余额"""
        if amount <= 0:
            return False

        conn = self.get_connection()
        cursor = conn.cursor()

        try:
            cursor.execute(
                "UPDATE users SET balance = balance - %s WHERE user_id = %s AND balance >= %s",
                (amount, user_id, amount),
            )
            conn.commit()
            return cursor.rowcount == 1
        except Exception as e:
            logger.error("扣除积分失败: %s", e)
            conn.rollback()
            return False
        finally:
            cursor.close()
            conn.close()

    def can_checkin(self, user_id: int) -> bool:
        """检查用户今天是否可以签到"""
        user = self.get_user(user_id)
        if not user:
            return False

        last_checkin = user.get("last_checkin")
        if not last_checkin:
            return True

        last_date = datetime.fromisoformat(last_checkin).date()
        today = datetime.now().date()

        return last_date < today

    def checkin(self, user_id: int) -> bool:
        """签到（积分制已下线：签到不再赠送积分，仅记录打卡）"""
        conn = self.get_connection()
        cursor = conn.cursor()

        try:
            cursor.execute(
                """
                UPDATE users
                SET last_checkin = NOW()
                WHERE user_id = %s
                AND (
                    last_checkin IS NULL
                    OR DATE(last_checkin) < CURDATE()
                )
                """,
                (user_id,),
            )
            conn.commit()
            return cursor.rowcount > 0

        except Exception as e:
            logger.error("签到失败: %s", e)
            conn.rollback()
            return False
        finally:
            cursor.close()
            conn.close()

    def add_verification(
        self,
        user_id: Optional[int],
        verification_type: str,
        verification_url: str,
        status: str,
        result: str = "",
        verification_id: str = "",
    ) -> bool:
        """添加验证记录（user_id 允许为 None 以记录网页端认证）"""
        conn = self.get_connection()
        cursor = conn.cursor()

        try:
            cursor.execute(
                """
                INSERT INTO verifications
                (user_id, verification_type, verification_url, verification_id, status, result, created_at)
                VALUES (%s, %s, %s, %s, %s, %s, NOW())
                """,
                (user_id, verification_type, verification_url, verification_id, status, result),
            )
            conn.commit()
            return True
        except Exception as e:
            logger.error("添加验证记录失败: %s", e)
            conn.rollback()
            return False
        finally:
            cursor.close()
            conn.close()

    def get_user_verifications(self, user_id: int) -> List[Dict]:
        """获取用户的验证记录"""
        conn = self.get_connection()
        cursor = conn.cursor(DictCursor)

        try:
            cursor.execute(
                """
                SELECT * FROM verifications
                WHERE user_id = %s
                ORDER BY created_at DESC
                """,
                (user_id,),
            )
            return list(cursor.fetchall())
        finally:
            cursor.close()
            conn.close()

    def create_card_key(
        self,
        key_code: str,
        balance: int,
        created_by: int,
        max_uses: int = 1,
        expire_days: Optional[int] = None,
        service_type: Optional[str] = None,
    ) -> bool:
        """创建卡密（可选绑定 service_type）"""
        conn = self.get_connection()
        cursor = conn.cursor()

        try:
            expire_at = None
            if expire_days:
                expire_at = datetime.now() + timedelta(days=expire_days)

            cursor.execute(
                """
                INSERT INTO card_keys
                (key_code, service_type, balance, max_uses, created_by, created_at, expire_at)
                VALUES (%s, %s, %s, %s, %s, NOW(), %s)
                """,
                (key_code, service_type, balance, max_uses, created_by, expire_at),
            )
            conn.commit()
            return True

        except pymysql.err.IntegrityError:
            logger.error("卡密已存在: %s", key_code)
            conn.rollback()
            return False
        except Exception as e:
            logger.error("创建卡密失败: %s", e)
            conn.rollback()
            return False
        finally:
            cursor.close()
            conn.close()

    def use_card_key(self, key_code: str, user_id: int) -> Optional[int]:
        """TG 端使用通用卡密兑换积分（带 FOR UPDATE 行锁防并发重复兑换）"""
        conn = self.get_connection()
        cursor = conn.cursor(DictCursor)

        try:
            cursor.execute(
                "SELECT * FROM card_keys WHERE key_code = %s FOR UPDATE",
                (key_code,),
            )
            card = cursor.fetchone()

            if not card:
                conn.rollback()
                return None

            # 商城单服务专项卡密仅限网页认证中心对应服务使用，禁止在 TG 端兑换为通用积分跨档套利
            if card.get("service_type"):
                conn.rollback()
                return -4

            if card["expire_at"] and datetime.now() > card["expire_at"]:
                conn.rollback()
                return -2

            if card["balance"] < 1 or (
                card["max_uses"] is not None and card["current_uses"] >= card["max_uses"]
            ):
                conn.rollback()
                return -1

            cursor.execute(
                "SELECT COUNT(*) as count FROM card_key_usage WHERE key_code = %s AND user_id = %s",
                (key_code, user_id),
            )
            count = cursor.fetchone()
            if count["count"] > 0:
                conn.rollback()
                return -3

            cursor.execute(
                "UPDATE card_keys SET current_uses = current_uses + 1 "
                "WHERE key_code = %s AND (max_uses IS NULL OR current_uses < max_uses)",
                (key_code,),
            )
            if cursor.rowcount != 1:
                conn.rollback()
                return -1

            cursor.execute(
                "INSERT INTO card_key_usage (key_code, user_id, used_at) VALUES (%s, %s, NOW())",
                (key_code, user_id),
            )

            cursor.execute(
                "UPDATE users SET balance = balance + %s WHERE user_id = %s",
                (card["balance"], user_id),
            )

            conn.commit()
            return card["balance"]

        except Exception as e:
            logger.error("使用卡密失败: %s", e)
            conn.rollback()
            return None
        finally:
            cursor.close()
            conn.close()

    def get_card_key_info(self, key_code: str) -> Optional[Dict]:
        """获取卡密信息"""
        conn = self.get_connection()
        cursor = conn.cursor(DictCursor)

        try:
            cursor.execute("SELECT * FROM card_keys WHERE key_code = %s", (key_code,))
            return cursor.fetchone()
        finally:
            cursor.close()
            conn.close()

    def get_all_card_keys(self, created_by: Optional[int] = None) -> List[Dict]:
        """获取所有卡密（可按创建者筛选）"""
        conn = self.get_connection()
        cursor = conn.cursor(DictCursor)

        try:
            if created_by:
                cursor.execute(
                    "SELECT * FROM card_keys WHERE created_by = %s ORDER BY created_at DESC",
                    (created_by,),
                )
            else:
                cursor.execute("SELECT * FROM card_keys ORDER BY created_at DESC")

            return list(cursor.fetchall())
        finally:
            cursor.close()
            conn.close()

    def get_all_user_ids(self) -> List[int]:
        """获取所有用户ID"""
        conn = self.get_connection()
        cursor = conn.cursor()

        try:
            cursor.execute("SELECT user_id FROM users")
            rows = cursor.fetchall()
            return [row[0] for row in rows]
        finally:
            cursor.close()
            conn.close()


Database = MySQLDatabase
