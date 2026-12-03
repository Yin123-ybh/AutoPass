import os
import time

_LOG_PATH = os.path.abspath(os.path.join(os.path.dirname(__file__), "../../service.log"))
_MAX_LOG_BYTES = 10 * 1024 * 1024  # 10MB 自动轮转


def log(msg):
    try:
        if os.path.exists(_LOG_PATH) and os.path.getsize(_LOG_PATH) > _MAX_LOG_BYTES:
            os.replace(_LOG_PATH, _LOG_PATH + ".1")
        with open(_LOG_PATH, "a", encoding="utf-8") as f:
            f.write("\n" + time.strftime("%Y-%m-%d %H:%M:%S", time.localtime()) + " " + str(msg))
    except OSError:
        pass
