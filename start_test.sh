#!/usr/bin/env bash
# 中转站本地测试：运行后打开 http://127.0.0.1:8000/test
set -e
cd "$(dirname "$0")"
[ -d .venv ] || python3 -m venv .venv
. .venv/bin/activate
pip install -q -r requirements.txt
export RELAY_LOCAL_TEST=1 DB_PATH=relay-test.db
echo "打开 http://127.0.0.1:8000/test （Ctrl+C 停止，密钥随之清空）"
exec python -m uvicorn app:app --host 127.0.0.1 --port 8000
