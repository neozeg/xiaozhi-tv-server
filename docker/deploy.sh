#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"

echo "==> 构建并启动 xiaozhi-tv 容器"
docker compose up -d --build

echo "==> 容器状态"
docker compose ps

echo "==> 等待服务就绪..."
for i in $(seq 1 30); do
    if curl -fsS http://127.0.0.1:1906/health >/dev/null 2>&1; then
        echo "==> 服务已就绪: http://127.0.0.1:1906"
        echo "==> 频道数: $(curl -fsS http://127.0.0.1:1906/api/channels | python3 -c 'import sys,json; print(json.load(sys.stdin)["count"])')"
        exit 0
    fi
    sleep 1
done

echo "!! 服务未就绪，请查看日志: docker compose logs -f" >&2
exit 1
