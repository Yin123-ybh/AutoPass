"""网页端认证 API —— 供发卡网站调用

工作流：买家在商城购买后获得卡密，在网页认证中心输入卡密 + SheerID 链接，
本服务校验卡密（MySQL card_keys，含服务类型绑定校验）并扣除 1 次使用机会，
后台受控并发执行认证流程，网页轮询进度。认证失败自动退回卡密使用次数。

接口：
    POST /api/web_verify/start          {key, service, sheerid_url}  Header: X-Auth-Token
    GET  /api/web_verify/status/<job_id>                            Header: X-Auth-Token
    GET  /healthz                       健康检查
"""
import hmac
import logging
import os
import threading
import time
import uuid
from typing import Optional

import httpx
import pymysql
from dotenv import load_dotenv
from flask import Flask, jsonify, request

from Boltnew.sheerid_verifier import SheerIDVerifier as BoltnewVerifier
from database_mysql import Database
from k12.sheerid_verifier import SheerIDVerifier as K12Verifier
from one.sheerid_verifier import SheerIDVerifier as OneVerifier
from spotify.sheerid_verifier import SheerIDVerifier as SpotifyVerifier

_BASE_DIR = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(_BASE_DIR, ".env"))


def _load_verify_token() -> str:
    token = (os.getenv("WEB_VERIFY_TOKEN") or "").strip()
    if token:
        return token
    cred_path = os.path.join(_BASE_DIR, ".credentials")
    if os.path.exists(cred_path):
        try:
            with open(cred_path, "r", encoding="utf-8") as fh:
                for line in fh:
                    if line.startswith("WEB_VERIFY_TOKEN="):
                        return line.split("=", 1)[1].strip().strip('"').strip("'")
        except OSError:
            pass
    raise RuntimeError("未配置环境变量 WEB_VERIFY_TOKEN，拒绝在无鉴权密钥下启动 web_verify 服务")


WEB_VERIFY_TOKEN = _load_verify_token()

# 服务注册表
SERVICES = {
    "gemini": {"name": "Gemini One Pro", "verifier": OneVerifier},
    "k12": {"name": "ChatGPT Teacher K12", "verifier": K12Verifier},
    "spotify": {"name": "Spotify Student", "verifier": SpotifyVerifier},
    "boltnew": {"name": "Bolt.new Teacher", "verifier": BoltnewVerifier},
}

# 屏蔽 httpx / httpcore 的 INFO 请求日志，防止外呼细节污染日志
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

logger = logging.getLogger(__name__)

app = Flask(__name__)
db = Database()

# 并发控制信号量（防止瞬时大量认证打满 CPU / Playwright）
MAX_GLOBAL_JOBS = int(os.getenv("WEB_VERIFY_MAX_CONCURRENCY", "12"))
PER_SERVICE_LIMIT = max(2, int(os.getenv("WEB_VERIFY_PER_SERVICE_LIMIT", "4")))
GLOBAL_SEMAPHORE = threading.BoundedSemaphore(MAX_GLOBAL_JOBS)
SERVICE_SEMAPHORES = {
    svc: threading.BoundedSemaphore(PER_SERVICE_LIMIT) for svc in SERVICES
}

# job 存储：job_id -> dict
JOBS = {}
JOBS_LOCK = threading.Lock()

# 线程名 -> job_id，用于日志路由（任务结束后自动清理）
THREAD_JOBS = {}


class JobLogHandler(logging.Handler):
    """捕获认证器日志，作为进度推给网页端"""

    def emit(self, record):
        job_id = THREAD_JOBS.get(threading.current_thread().name)
        if not job_id:
            return
        with JOBS_LOCK:
            job = JOBS.get(job_id)
            if job is not None:
                msg = record.getMessage()
                if any(
                    k in msg
                    for k in ("步骤", "学生信息", "教师信息", "邮箱", "学校", "PNG", "✅", "❌", "截图", "上传", "申请新的")
                ):
                    job["steps"].append({"t": time.time(), "text": msg})


for _mod in (
    "one.sheerid_verifier",
    "k12.sheerid_verifier",
    "spotify.sheerid_verifier",
    "Boltnew.sheerid_verifier",
):
    logging.getLogger(_mod).addHandler(JobLogHandler())


def check_auth() -> bool:
    provided = request.headers.get("X-Auth-Token") or ""
    return bool(provided) and hmac.compare_digest(provided, WEB_VERIFY_TOKEN)


def reserve_key(key_code: str, service_id: str):
    """原子预留一次卡密使用：校验服务绑定、余额、次数与过期时间"""
    conn = db.get_connection()
    try:
        with conn.cursor(pymysql.cursors.DictCursor) as cursor:
            cursor.execute("SELECT * FROM card_keys WHERE key_code = %s FOR UPDATE", (key_code,))
            card = cursor.fetchone()
            if not card:
                conn.rollback()
                return None, "卡密不存在，请检查是否输入正确", None

            bound_service = card.get("service_type")
            if bound_service and bound_service != service_id:
                conn.rollback()
                expected_name = SERVICES.get(bound_service, {}).get("name", bound_service)
                return (
                    None,
                    f"该卡密仅适用于「{expected_name}」，请在页面切换对应认证服务后重试",
                    bound_service,
                )

            if card["balance"] < 1:
                conn.rollback()
                return None, "卡密额度已用完", None
            if card["max_uses"] is not None and card["current_uses"] >= card["max_uses"]:
                conn.rollback()
                return None, "卡密使用次数已用完", None
            if card["expire_at"] and card["expire_at"].timestamp() < time.time():
                conn.rollback()
                return None, "卡密已过期", None

            cursor.execute(
                "UPDATE card_keys SET balance = balance - 1, current_uses = current_uses + 1 "
                "WHERE key_code = %s AND balance >= 1 "
                "AND (max_uses IS NULL OR current_uses < max_uses)",
                (key_code,),
            )
            if cursor.rowcount != 1:
                conn.rollback()
                return None, "卡密核销失败，请稍后重试", None

            conn.commit()
            return card, None, None
    except Exception as e:
        conn.rollback()
        logger.error("卡密核销异常: %s", e)
        return None, "卡密核销服务繁忙，请稍后再试", None
    finally:
        conn.close()


def refund_key(key_code: str):
    """认证失败：安全退回卡密使用次数"""
    conn = db.get_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                "UPDATE card_keys "
                "SET balance = balance + 1, "
                "    current_uses = GREATEST(0, current_uses - 1) "
                "WHERE key_code = %s",
                (key_code,),
            )
            conn.commit()
    except Exception as e:
        conn.rollback()
        logger.error("退回卡密额度失败 (%s): %s", key_code[:6] + "***", e)
    finally:
        conn.close()


def _poll_boltnew_reward_code(verification_id: str, max_wait: int = 25, interval: int = 5) -> Optional[str]:
    """Bolt.new 文档提交后轮询获取优惠认证码"""
    deadline = time.time() + max_wait
    with httpx.Client(timeout=15.0) as client:
        while time.time() < deadline:
            try:
                resp = client.get(f"https://my.sheerid.com/rest/v2/verification/{verification_id}")
                if resp.status_code == 200:
                    data = resp.json()
                    step = data.get("currentStep")
                    if step == "success":
                        code = data.get("rewardCode") or (data.get("rewardData") or {}).get("rewardCode")
                        if code:
                            return code
                    elif step == "error":
                        return None
            except Exception as e:
                logger.warning("轮询 Bolt.new 认证码异常: %s", e)
            time.sleep(interval)
    return None


def _parse_service_link(service_id: str, sheerid_url: str):
    """校验并解析不同服务的 SheerID 链接"""
    if not sheerid_url.startswith(("https://", "http://")) or "sheerid.com" not in sheerid_url.lower():
        return None, "无效的 SheerID 链接，请复制浏览器地址栏完整链接"

    verifier_cls = SERVICES[service_id]["verifier"]
    verification_id = verifier_cls.parse_verification_id(sheerid_url)
    if service_id == "boltnew":
        external_user_id = BoltnewVerifier.parse_external_user_id(sheerid_url)
        if not verification_id and not external_user_id:
            return None, "无效的 Bolt.new 认证链接（需包含 verificationId 或 externalUserId 参数）"
        return verification_id or "", None

    if not verification_id:
        return None, "无效的 SheerID 链接（需包含 verificationId= 参数）"
    return verification_id, None


def run_job(job_id: str, service_id: str, sheerid_url: str, verification_id: str, key_code: str):
    job = JOBS.get(job_id)
    if not job:
        THREAD_JOBS.pop(job_id, None)
        return

    verifier_cls = SERVICES[service_id]["verifier"]
    svc_sem = SERVICE_SEMAPHORES[service_id]

    try:
        with GLOBAL_SEMAPHORE, svc_sem:
            if service_id == "boltnew":
                verifier = verifier_cls(sheerid_url, verification_id=verification_id or None)
            else:
                verifier = verifier_cls(verification_id)

            result = verifier.verify()
            success = bool(result.get("success"))
            resolved_vid = result.get("verification_id") or verification_id or ""
            reward_code = result.get("reward_code")

            if success and service_id == "boltnew" and resolved_vid and not reward_code:
                with JOBS_LOCK:
                    job["steps"].append({"t": time.time(), "text": "🔍 文档已提交，正在查询 Bolt.new 优惠码（约 5–25 秒）…"})
                reward_code = _poll_boltnew_reward_code(resolved_vid)

            pending = bool(result.get("pending", False))
            if reward_code:
                pending = False

            with JOBS_LOCK:
                job["status"] = "success" if success else "failed"
                job["result"] = {
                    "success": success,
                    "pending": pending,
                    "redirect_url": result.get("redirect_url"),
                    "reward_code": reward_code,
                    "verification_id": resolved_vid,
                    "message": result.get("message") or ("认证成功" if success else "认证失败"),
                }
                if not success:
                    job["steps"].append({"t": time.time(), "text": "❌ 认证失败，卡密额度已自动退回，可重新使用"})

            if not success:
                refund_key(key_code)

            db.add_verification(
                user_id=None,
                verification_type=service_id,
                verification_url=sheerid_url,
                status="success" if success else "failed",
                result=str(result)[:2000],
                verification_id=resolved_vid,
            )
    except Exception as e:  # noqa: BLE001
        logger.error("Web 认证任务出错: %s", e)
        refund_key(key_code)
        with JOBS_LOCK:
            job["status"] = "failed"
            job["result"] = {"success": False, "message": "处理过程中出现异常，卡密额度已退回"}
            job["steps"].append({"t": time.time(), "text": "❌ 处理异常，卡密额度已自动退回，请稍后重试"})
    finally:
        THREAD_JOBS.pop(job_id, None)


def _cleanup_expired_jobs():
    """清理 1 小时前的已完成历史任务"""
    now = time.time()
    expired = [
        k for k, v in JOBS.items()
        if v.get("status") != "running" and now - v.get("created", now) > 3600
    ]
    for k in expired:
        JOBS.pop(k, None)


@app.get("/healthz")
def healthz():
    ok = db.ping()
    return jsonify({"ok": ok, "service": "web_verify"}), (200 if ok else 503)


@app.post("/api/web_verify/start")
def start():
    if not check_auth():
        return jsonify({"success": False, "message": "无权限"}), 403

    data = request.get_json(silent=True) or {}
    key_code = (data.get("key") or "").strip()
    service_id = (data.get("service") or "").strip()
    sheerid_url = (data.get("sheerid_url") or "").strip()

    if not key_code or not sheerid_url:
        return jsonify({"success": False, "message": "卡密和 SheerID 链接不能为空"}), 400
    if len(key_code) > 100 or len(sheerid_url) > 2048:
        return jsonify({"success": False, "message": "参数长度超出限制"}), 400
    if service_id not in SERVICES:
        return jsonify({"success": False, "message": "不支持的认证服务"}), 400

    verification_id, link_err = _parse_service_link(service_id, sheerid_url)
    if link_err:
        return jsonify({"success": False, "message": link_err}), 400

    card, err, expected_service = reserve_key(key_code, service_id)
    if err:
        payload = {"success": False, "message": err}
        if expected_service:
            payload["expected_service"] = expected_service
        return jsonify(payload), 200

    job_id = uuid.uuid4().hex[:24]
    id_hint = f"验证ID: {verification_id}，" if verification_id else ""
    with JOBS_LOCK:
        _cleanup_expired_jobs()
        JOBS[job_id] = {
            "status": "running",
            "service": service_id,
            "service_name": SERVICES[service_id]["name"],
            "verification_id": verification_id,
            "steps": [
                {"t": time.time(), "text": "✅ 卡密核销成功，正在进入认证队列"},
                {"t": time.time(), "text": f"{id_hint}预计耗时 1–2 分钟"},
            ],
            "result": None,
            "created": time.time(),
        }
        THREAD_JOBS[job_id] = job_id

    threading.Thread(
        target=run_job,
        args=(job_id, service_id, sheerid_url, verification_id, key_code),
        name=job_id,
        daemon=True,
    ).start()
    return jsonify({"success": True, "job_id": job_id})


@app.get("/api/web_verify/status/<job_id>")
def status(job_id):
    if not check_auth():
        return jsonify({"success": False, "message": "无权限"}), 403
    with JOBS_LOCK:
        _cleanup_expired_jobs()
        job = JOBS.get(job_id)
        if not job:
            return jsonify({"success": False, "message": "任务不存在或已过期"}), 404
        return jsonify({
            "success": True,
            "status": job["status"],
            "service_name": job["service_name"],
            "steps": list(job["steps"]),
            "result": job["result"],
        })


def main():
    from waitress import serve

    logging.basicConfig(
        level=logging.INFO,
        format="[%(asctime)s] [%(levelname)s] %(message)s",
        datefmt="%H:%M:%S",
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)

    host = os.getenv("WEB_VERIFY_HOST", "127.0.0.1")
    port = int(os.getenv("WEB_VERIFY_PORT", "5001"))
    threads = int(os.getenv("WEB_VERIFY_THREADS", "12"))
    logger.info("Web Verify API 启动: http://%s:%s (threads=%s)", host, port, threads)
    serve(app, host=host, port=port, threads=threads)


if __name__ == "__main__":
    main()
