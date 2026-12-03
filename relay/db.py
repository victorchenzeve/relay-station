"""数据库：SQLite 单文件。表结构见 SCHEMA。多实例部署时请换成共享数据库（见 README）。"""
import hashlib
import json
import os
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB_PATH = os.environ.get("DB_PATH", str(ROOT / "relay.db"))

SCHEMA = """
CREATE TABLE IF NOT EXISTS users(
  id INTEGER PRIMARY KEY, email TEXT UNIQUE NOT NULL, password_hash TEXT,
  role TEXT NOT NULL DEFAULT 'user', balance INTEGER NOT NULL DEFAULT 0, disabled INTEGER DEFAULT 0, created REAL);
CREATE TABLE IF NOT EXISTS sessions(
  token_hash TEXT PRIMARY KEY, user_id INTEGER NOT NULL, expires REAL NOT NULL);
CREATE TABLE IF NOT EXISTS api_keys(
  id TEXT PRIMARY KEY, user_id INTEGER NOT NULL, key_hash TEXT UNIQUE NOT NULL,
  hint TEXT, description TEXT, revoked INTEGER DEFAULT 0, created REAL);
CREATE TABLE IF NOT EXISTS channels(
  id INTEGER PRIMARY KEY, name TEXT NOT NULL, upstream TEXT NOT NULL, base_url TEXT NOT NULL,
  api_key TEXT NOT NULL, models TEXT NOT NULL DEFAULT '*', weight INTEGER NOT NULL DEFAULT 1,
  priority INTEGER NOT NULL DEFAULT 0, enabled INTEGER NOT NULL DEFAULT 1,
  cooldown_until REAL DEFAULT 0, fail_count INTEGER DEFAULT 0, last_error TEXT,
  used_count INTEGER DEFAULT 0, created REAL);
CREATE TABLE IF NOT EXISTS models(
  id TEXT PRIMARY KEY, upstream TEXT NOT NULL, kind TEXT NOT NULL, pricing TEXT NOT NULL,
  enabled INTEGER NOT NULL DEFAULT 1, note TEXT);
CREATE TABLE IF NOT EXISTS jobs(
  task_id TEXT PRIMARY KEY, upstream TEXT, user_id INTEGER NOT NULL, model TEXT, channel_id INTEGER,
  cost INTEGER, settled TEXT, created REAL);
CREATE TABLE IF NOT EXISTS ledger(
  id INTEGER PRIMARY KEY, user_id INTEGER, delta INTEGER, reason TEXT, model TEXT, channel_id INTEGER, ts REAL);
CREATE TABLE IF NOT EXISTS orders(
  id TEXT PRIMARY KEY, user_id INTEGER NOT NULL, amount INTEGER NOT NULL, provider TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending', provider_ref TEXT, created REAL, paid REAL);
"""


@contextmanager
def db():
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def sha(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()


def book(c, user_id: int, delta: int, reason: str, model: str | None = None, channel_id: int | None = None):
    c.execute("UPDATE users SET balance=balance+? WHERE id=?", (delta, user_id))
    c.execute("INSERT INTO ledger(user_id,delta,reason,model,channel_id,ts) VALUES(?,?,?,?,?,?)",
              (user_id, delta, reason, model, channel_id, time.time()))


# 旧版本（v0.2）数据库缺的列：启动时自动补上，老数据照常可用
MIGRATIONS = {
    "users": {"password_hash": "TEXT", "role": "TEXT NOT NULL DEFAULT 'user'", "disabled": "INTEGER DEFAULT 0"},
    "jobs": {"channel_id": "INTEGER"},
    "ledger": {"model": "TEXT", "channel_id": "INTEGER"},
}


def init():
    with db() as c:
        c.executescript(SCHEMA)
        for table, cols in MIGRATIONS.items():
            have = {r["name"] for r in c.execute(f"PRAGMA table_info({table})")}
            for col, decl in cols.items():
                if col not in have:
                    c.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")
        # 第一次启动：从 models.json 导入模型和价格
        if not c.execute("SELECT 1 FROM models LIMIT 1").fetchone():
            catalog = json.loads((ROOT / "models.json").read_text(encoding="utf-8"))
            for m in catalog["models"]:
                c.execute("INSERT INTO models(id,upstream,kind,pricing,note) VALUES(?,?,?,?,?)",
                          (m["id"], m["upstream"], m["kind"], json.dumps(m["pricing"]), m.get("note")))
        # 第一次启动：环境变量里的上游密钥各建一个渠道（兼容 v0.2 的配置方式）
        if not c.execute("SELECT 1 FROM channels LIMIT 1").fetchone():
            from .upstreams import DEFAULT_BASES
            for up, key_env, base_env in (("ark", "UPSTREAM_ARK_KEY", "UPSTREAM_ARK_BASE"),
                                          ("dashscope", "UPSTREAM_DASHSCOPE_KEY", "UPSTREAM_DASHSCOPE_BASE")):
                if os.environ.get(key_env):
                    c.execute("INSERT INTO channels(name,upstream,base_url,api_key,created) VALUES(?,?,?,?,?)",
                              (f"{up}-env", up, os.environ.get(base_env, DEFAULT_BASES[up]),
                               os.environ[key_env], time.time()))
