from contextlib import contextmanager
import datetime
import os
from urllib.parse import quote_plus

from flask import Flask
from flask_cors import CORS
from flask_jwt_extended import JWTManager
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from flask_sqlalchemy import SQLAlchemy as BaseSQLAlchemy
from sqlalchemy import event
from sqlalchemy.engine import Engine


def _load_local_env():
    """轻量加载 kamiFaka/.env（不依赖第三方 dotenv 包）"""
    env_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../.env")
    if not os.path.exists(env_path):
        return
    try:
        with open(env_path, "r", encoding="utf-8") as fh:
            for raw in fh:
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k = k.strip()
                v = v.strip().strip('"').strip("'")
                if k and k not in os.environ:
                    os.environ[k] = v
    except OSError:
        pass


_load_local_env()

# SQLite 开启 WAL 模式与 busy_timeout，降低并发读写锁冲突
@event.listens_for(Engine, "connect")
def _set_sqlite_pragma(dbapi_connection, _connection_record):
    module_name = type(dbapi_connection).__module__
    if "sqlite" in module_name:
        cursor = dbapi_connection.cursor()
        try:
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("PRAGMA synchronous=NORMAL")
            cursor.execute("PRAGMA busy_timeout=30000")
        finally:
            cursor.close()


from werkzeug.middleware.proxy_fix import ProxyFix

# 通用组件
app = Flask(__name__, static_folder="../../dist/static", template_folder="../../dist")
if os.getenv("TRUST_PROXY", "1") == "1":
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

# CORS：可通过环境变量 CORS_ORIGINS 限定生产域名（多个域名逗号分隔）
_cors_origins = os.getenv("CORS_ORIGINS", "*").strip()
if "," in _cors_origins:
    _cors_origins = [o.strip() for o in _cors_origins.split(",") if o.strip()]
CORS(app, resources={r"/*": {"origins": _cors_origins}})

# 限流配置（生产环境可通过 RATELIMIT_STORAGE_URL=redis://... 接入 Redis）
_limiter_kwargs = {
    "key_func": get_remote_address,
    "default_limits": ["20000 per day", "2000 per hour"],
}
_storage_uri = os.getenv("RATELIMIT_STORAGE_URL", "").strip()
if _storage_uri:
    app.config["RATELIMIT_STORAGE_URL"] = _storage_uri
    app.config["RATELIMIT_STORAGE_URI"] = _storage_uri

limiter = Limiter(app, **_limiter_kwargs)


class SQLAlchemy(BaseSQLAlchemy):
    @contextmanager
    def auto_commit_db(self):
        """复用 Flask-SQLAlchemy 自带的线程安全 scoped_session，避免每次新建导致连接泄漏"""
        try:
            yield
            self.session.commit()
        except Exception:
            self.session.rollback()
            raise


# 数据库路径与多后端支持
SQL_PATH = os.path.abspath(os.path.join(os.path.dirname(__file__), "../../public/sql"))
os.makedirs(SQL_PATH, exist_ok=True)


def _build_db_uri() -> str:
    explicit = os.getenv("DATABASE_URL", "").strip()
    if explicit:
        return explicit

    db_type = os.getenv("DB_TYPE", "Sqlite").strip().lower()
    if db_type == "mysql":
        host = os.getenv("DB_HOST", "127.0.0.1")
        port = os.getenv("DB_PORT", "3306")
        user = quote_plus(os.getenv("DB_USER", "kamifaka"))
        pwd = quote_plus(os.getenv("DB_PASSWORD", ""))
        dbname = os.getenv("DB_DATABASE", "kamifaka")
        return f"mysql+pymysql://{user}:{pwd}@{host}:{port}/{dbname}?charset=utf8mb4"
    if db_type in ("postgresql", "postgres"):
        host = os.getenv("DB_HOST", "127.0.0.1")
        port = os.getenv("DB_PORT", "5432")
        user = quote_plus(os.getenv("DB_USER", "kamifaka"))
        pwd = quote_plus(os.getenv("DB_PASSWORD", ""))
        dbname = os.getenv("DB_DATABASE", "kamifaka")
        return f"postgresql+psycopg2://{user}:{pwd}@{host}:{port}/{dbname}"

    return "sqlite:///" + os.path.join(SQL_PATH, "kamifaka.db")


_db_uri = _build_db_uri()
app.config["SQLALCHEMY_DATABASE_URI"] = _db_uri
app.config["SQLALCHEMY_BINDS"] = {"order": "sqlite:///" + os.path.join(SQL_PATH, "middle.db")}
app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False

if _db_uri.startswith("sqlite:"):
    app.config["SQLALCHEMY_ENGINE_OPTIONS"] = {
        "connect_args": {"timeout": 30, "check_same_thread": False},
    }
else:
    app.config["SQLALCHEMY_ENGINE_OPTIONS"] = {
        "pool_pre_ping": True,
        "pool_recycle": 1800,
    }

import secrets

_jwt_secret = os.getenv("JWT_SECRET_KEY", "").strip()
if not _jwt_secret:
    # 未配置 JWT_SECRET_KEY 时自动生成进程级高熵随机密钥（建议在 .env 中固定配置）
    _jwt_secret = secrets.token_urlsafe(48)

app.config["JWT_SECRET_KEY"] = _jwt_secret
app.config["JWT_ACCESS_TOKEN_EXPIRES"] = datetime.timedelta(hours=int(os.getenv("JWT_EXPIRES_HOURS", "2")))

jwt = JWTManager(app)
db = SQLAlchemy(app)
