import atexit
import fcntl
import os
import tempfile

from flask_apscheduler import APScheduler
from werkzeug.utils import redirect

from service.api.admin import admin
from service.api.common import common
from service.api.db import app, db
from service.api.user import base
from service.util.auto_task import clean_tmp_order

for bp in (base, admin, common):
    app.register_blueprint(bp)


def _run_clean_tmp_order():
    with app.app_context():
        try:
            clean_tmp_order()
        finally:
            db.session.remove()


def _init_scheduler_once():
    """多 Gunicorn worker 下通过文件排他锁确保仅一个进程启动定时清理任务"""
    lock_path = os.path.join(tempfile.gettempdir(), "kamifaka_apscheduler.lock")
    lock_fh = open(lock_path, "w")
    try:
        fcntl.flock(lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        lock_fh.close()
        return

    scheduler = APScheduler()
    scheduler.init_app(app)
    scheduler.add_job(
        func=_run_clean_tmp_order,
        id="clean_tmp_order",
        trigger="cron",
        day_of_week="0-6",
        hour=4,
        minute=27,
        second=0,
        replace_existing=True,
    )
    scheduler.start()

    def _cleanup_lock():
        try:
            scheduler.shutdown(wait=False)
        except Exception:
            pass
        try:
            fcntl.flock(lock_fh, fcntl.LOCK_UN)
            lock_fh.close()
        except OSError:
            pass

    atexit.register(_cleanup_lock)


_init_scheduler_once()


@app.errorhandler(404)
def page_not_found(_e):
    return redirect("/")


if __name__ == "__main__":
    app.run(debug=False, host="0.0.0.0")
