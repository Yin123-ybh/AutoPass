"""Telegram 机器人主程序"""
import logging
import os
import socket
import subprocess
import sys
import threading
import time
from functools import partial

from telegram.ext import Application, CommandHandler

from config import BOT_TOKEN
from database_mysql import Database
from handlers.user_commands import (
    start_command,
    about_command,
    help_command,
    balance_command,
    checkin_command,
    invite_command,
    use_command,
)
from handlers.verify_commands import (
    verify_command,
    verify2_command,
    verify3_command,
    verify4_command,
    getV4Code_command,
)
from handlers.admin_commands import (
    addbalance_command,
    block_command,
    white_command,
    blacklist_command,
    genkey_command,
    listkeys_command,
    broadcast_command,
)

# 配置日志（屏蔽 httpx/httpcore 的 INFO 请求日志，防止 URL 中的 Bot Token 写入日志文件）
logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)


async def error_handler(update: object, context) -> None:
    """全局错误处理"""
    logger.exception("处理更新时发生异常: %s", context.error, exc_info=context.error)


def _port_open(port: int) -> bool:
    """检测本机端口是否已被监听"""
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1):
            return True
    except OSError:
        return False


def ensure_web_verify():
    """确保网页认证 API (web_verify.py, 端口5001) 在运行。

    launchd KeepAlive 负责本进程的存续；本进程每次启动时拉起
    web_verify 子进程，实现认证 API 的常驻自愈。
    容器化独立编排时可设置 SKIP_LOCAL_WEB_VERIFY=1 跳过子进程拉起。
    """
    if os.getenv("SKIP_LOCAL_WEB_VERIFY") == "1":
        logger.info("检测到 SKIP_LOCAL_WEB_VERIFY=1，由独立容器托管 Web 认证 API")
        return
    port = int(os.getenv("WEB_VERIFY_PORT", "5001"))
    if _port_open(port):
        logger.info("Web 认证 API 已在运行 (端口%s)，跳过启动", port)
        return
    try:
        log_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs")
        os.makedirs(log_dir, exist_ok=True)
        log_fh = open(os.path.join(log_dir, "webverify.log"), "ab")
        subprocess.Popen(
            [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "web_verify.py")],
            stdout=log_fh, stderr=log_fh,
            cwd=os.path.dirname(os.path.abspath(__file__)),
            start_new_session=True,  # 独立会话：父进程重启不连带杀掉认证 API
        )
        logger.info("已拉起 Web 认证 API 子进程 (端口5001)")
        time.sleep(1.5)
    except Exception as e:
        logger.error("拉起 Web 认证 API 失败: %s", e)


def _start_web_verify_watchdog():
    """后台守护巡检：若 web_verify 进程意外退出，自动拉起恢复"""
    if os.getenv("SKIP_LOCAL_WEB_VERIFY") == "1":
        return

    def _loop():
        while True:
            time.sleep(20)
            try:
                ensure_web_verify()
            except Exception as e:
                logger.warning("web_verify 守护巡检异常: %s", e)

    threading.Thread(target=_loop, name="web-verify-watchdog", daemon=True).start()


def main():
    """主函数"""
    # 拉起网页认证 API 并启动常驻自愈巡检（幂等，端口占用则跳过）
    ensure_web_verify()
    _start_web_verify_watchdog()

    # 初始化数据库
    db = Database()

    # 创建应用 - 启用并发处理
    application = (
        Application.builder()
        .token(BOT_TOKEN)
        .concurrent_updates(True)  # 🔥 关键：启用并发处理多个命令
        .build()
    )

    # 注册用户命令（使用 partial 传递 db 参数）
    application.add_handler(CommandHandler("start", partial(start_command, db=db)))
    application.add_handler(CommandHandler("about", partial(about_command, db=db)))
    application.add_handler(CommandHandler("help", partial(help_command, db=db)))
    application.add_handler(CommandHandler("balance", partial(balance_command, db=db)))
    application.add_handler(CommandHandler("qd", partial(checkin_command, db=db)))
    application.add_handler(CommandHandler("invite", partial(invite_command, db=db)))
    application.add_handler(CommandHandler("use", partial(use_command, db=db)))

    # 注册验证命令
    application.add_handler(CommandHandler("verify", partial(verify_command, db=db)))
    application.add_handler(CommandHandler("verify2", partial(verify2_command, db=db)))
    application.add_handler(CommandHandler("verify3", partial(verify3_command, db=db)))
    application.add_handler(CommandHandler("verify4", partial(verify4_command, db=db)))
    application.add_handler(CommandHandler("getV4Code", partial(getV4Code_command, db=db)))

    # 注册管理员命令
    application.add_handler(CommandHandler("addbalance", partial(addbalance_command, db=db)))
    application.add_handler(CommandHandler("block", partial(block_command, db=db)))
    application.add_handler(CommandHandler("white", partial(white_command, db=db)))
    application.add_handler(CommandHandler("blacklist", partial(blacklist_command, db=db)))
    application.add_handler(CommandHandler("genkey", partial(genkey_command, db=db)))
    application.add_handler(CommandHandler("listkeys", partial(listkeys_command, db=db)))
    application.add_handler(CommandHandler("broadcast", partial(broadcast_command, db=db)))

    # 注册错误处理器
    application.add_error_handler(error_handler)

    logger.info("机器人启动中...")
    application.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
