#!/bin/sh
# 初始化发卡商城独立数据库并授权给业务账号（供 docker-compose.prod.yml 首次启动自动执行）
set -e
mysql -uroot -p"${MYSQL_ROOT_PASSWORD}" <<-EOSQL
    CREATE DATABASE IF NOT EXISTS \`${KAMIFAKA_DB_NAME:-kamifaka}\` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;
    GRANT ALL PRIVILEGES ON \`${KAMIFAKA_DB_NAME:-kamifaka}\`.* TO '${MYSQL_USER}'@'%';
    FLUSH PRIVILEGES;
EOSQL
