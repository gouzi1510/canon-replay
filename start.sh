#!/usr/bin/env bash
# canon-replay 一键启动（macOS / Linux）
#
# 用法：
#     ./start.sh            启动并自动开浏览器
#     CANON_REPLAY_OPEN_BROWSER=0 ./start.sh   不开浏览器
#
# 首次运行会自动装依赖 + 构建前端。

set -euo pipefail
cd "$(dirname "$0")"

PY=""
for c in .venv/bin/python venv/bin/python python3 python; do
  if command -v "$c" >/dev/null 2>&1; then PY="$c"; break; fi
done

if [ -z "$PY" ]; then
  echo "  [X] 没找到 Python 3，请先安装。"
  exit 1
fi

echo "  正在启动 canon-replay ..."
echo "  （首次运行会自动安装依赖并构建前端，可能要几分钟）"
echo

exec "$PY" "$PWD/start.py"
