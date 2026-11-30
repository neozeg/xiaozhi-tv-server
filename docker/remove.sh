#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"

echo "==> 停止并删除 xiaozhi-tv 容器"
docker compose down

echo "==> 删除镜像（可选，释放磁盘）"
docker rmi xiaozhi-tv:local 2>/dev/null || true

echo "==> 已删除。目录内文件未动，随时可重新 deploy.sh 恢复。"
