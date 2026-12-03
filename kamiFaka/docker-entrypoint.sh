#!/bin/sh
set -e

echo "==== AutoPass 发卡商城 (kamiFaka) 启动中 ===="

mkdir -p /usr/src/app/public/images \
         /usr/src/app/public/sql \
         /usr/src/app/public/backups

if [ ! -e '/usr/src/app/public/images/null.png' ]; then
    cp -a /usr/src/app/service/system/* /usr/src/app/public/images/
fi

# 初始化表结构（若已存在管理员记录则自动跳过，不会覆盖线上数据）
python init_mysql.py

# SQLite 默认单 worker 避免多进程锁冲突；MySQL/PostgreSQL 默认 4 workers
if [ -n "${GUNICORN_WORKERS}" ]; then
    WORKERS="${GUNICORN_WORKERS}"
elif [ "${DB_TYPE:-Sqlite}" = "Sqlite" ] && [ -z "${DATABASE_URL}" ]; then
    WORKERS=1
else
    WORKERS=4
fi

echo "程序初始化完成，启动 Gunicorn (workers=${WORKERS})..."
exec gunicorn -k gevent \
    --bind 0.0.0.0:8000 \
    --workers "${WORKERS}" \
    --timeout 120 \
    --log-level warning \
    app:app
