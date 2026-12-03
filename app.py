"""轻量化中转站 v0.2

用户注册拿到 sk- 密钥 → 用这个密钥按【火山方舟 / 阿里百炼的官方接口格式】调用本站 →
本站换上平台自己的上游密钥转发 → 按张/按任务预扣费，失败退款 → 每密钥限流。

接口路径和格式沿用火山方舟/阿里百炼官方，任何会说这两种格式的工具都能直接接；不修改用户现有的御(YU)。

运行：UPSTREAM_ARK_KEY=... UPSTREAM_DASHSCOPE_KEY=... ADMIN_TOKEN=... uvicorn app:app --port 8000
"""
import hashlib
import logging
import json
import os
import secrets
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import httpx
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel

# ---------- 配置：平台自己的上游密钥，用户永远看不到 ----------
UPSTREAMS = {
    "ark": {
        "base": os.environ.get("UPSTREAM_ARK_BASE", "https://ark.cn-beijing.volces.com/api/v3"),
        "key": os.environ.get("UPSTREAM_ARK_KEY", ""),
    },
    "dashscope": {
        "base": os.environ.get("UPSTREAM_DASHSCOPE_BASE", "https://dashscope.aliyuncs.com/api/v1"),
        "key": os.environ.get("UPSTREAM_DASHSCOPE_KEY", ""),
    },
}
ADMIN_TOKEN = os.environ.get("ADMIN_TOKEN", "")
DB_PATH = os.environ.get("DB_PATH", "relay.db")
SIGNUP_CREDITS = int(os.environ.get("SIGNUP_CREDITS", "100"))  # 注册赠送额度（分）
RATE_PER_MIN = int(os.environ.get("RATE_PER_MIN", "20"))
CATALOG = json.loads((Path(__file__).parent / "models.json").read_text(encoding="utf-8"))
MODELS = {m["id"]: m for m in CATALOG["models"]}

log = logging.getLogger("relay")
if os.environ.get("RELAY_LOCAL_TEST") == "1":
    # 本地测试时把日志也写到 relay-test.log，方便排查（不记录密钥和请求体）
    try:
        _fh = logging.FileHandler(Path(__file__).with_name("relay-test.log"), encoding="utf-8")
    except OSError:  # 日志文件被别的窗口占着（Windows 常见）时，不写文件日志，服务照常启动
        _fh = None
    if _fh:
        _fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
        for _name in ("relay", "uvicorn.error", "uvicorn.access"):
            logging.getLogger(_name).addHandler(_fh)
    logging.getLogger("relay").setLevel(logging.INFO)

app = FastAPI(title="Relay", version="0.2")
# 上游是国内的方舟/百炼，默认直连，不走系统代理（本机开着 Clash 之类时，走代理会绕路甚至卡住）。
# 部署环境确实需要代理才能出网时，设 RELAY_USE_PROXY=1。
USE_PROXY = os.environ.get("RELAY_USE_PROXY") == "1"
client = httpx.AsyncClient(timeout=httpx.Timeout(300, connect=10), trust_env=USE_PROXY)


# ---------- 数据库 ----------
@contextmanager
def db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


with db() as c:
    c.executescript(
        """
        CREATE TABLE IF NOT EXISTS users(
          id INTEGER PRIMARY KEY, email TEXT UNIQUE NOT NULL, balance INTEGER NOT NULL, created REAL);
        CREATE TABLE IF NOT EXISTS api_keys(
          id TEXT PRIMARY KEY, user_id INTEGER NOT NULL, key_hash TEXT UNIQUE NOT NULL,
          hint TEXT, description TEXT, revoked INTEGER DEFAULT 0, created REAL);
        CREATE TABLE IF NOT EXISTS jobs(
          task_id TEXT PRIMARY KEY, upstream TEXT, user_id INTEGER NOT NULL, model TEXT,
          cost INTEGER, settled TEXT, created REAL);
        CREATE TABLE IF NOT EXISTS ledger(
          id INTEGER PRIMARY KEY, user_id INTEGER, delta INTEGER, reason TEXT, ts REAL);
        """
    )


def hash_key(k: str) -> str:
    return hashlib.sha256(k.encode()).hexdigest()


def _book(c, user_id: int, delta: int, reason: str):
    c.execute("UPDATE users SET balance=balance+? WHERE id=?", (delta, user_id))
    c.execute("INSERT INTO ledger(user_id,delta,reason,ts) VALUES(?,?,?,?)", (user_id, delta, reason, time.time()))


def charge(user_id: int, amount: int, reason: str):
    """原子预扣：余额不够直接 402，不会并发透支。"""
    with db() as c:
        if c.execute("UPDATE users SET balance=balance-? WHERE id=? AND balance>=?",
                     (amount, user_id, amount)).rowcount == 0:
            raise HTTPException(402, "insufficient balance")
        c.execute("INSERT INTO ledger(user_id,delta,reason,ts) VALUES(?,?,?,?)",
                  (user_id, -amount, reason, time.time()))


class charged:
    """预扣之后如果中转站自己出了任何异常，自动退款再把错误抛出去，保证钱不会卡住。"""

    def __init__(self, user_id: int, amount: int):
        self.user_id, self.amount = user_id, amount

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        if exc_type is not None and not (exc_type is HTTPException and getattr(exc, "status_code", 0) == 402):
            log.exception("request failed after charge; refunding %s", self.amount)
            refund(self.user_id, self.amount, f"relay error {exc_type.__name__}")
        return False


def refund(user_id: int, amount: int, reason: str):
    if amount > 0:
        with db() as c:
            _book(c, user_id, amount, "refund: " + reason)


# ---------- 鉴权 + 限流 ----------
_buckets: dict[int, list[float]] = {}
_lock = threading.Lock()


def rate_limit(user_id: int):
    now = time.time()
    with _lock:
        hits = [t for t in _buckets.get(user_id, []) if now - t < 60]
        if len(hits) >= RATE_PER_MIN:
            raise HTTPException(429, f"rate limit: {RATE_PER_MIN}/min")
        hits.append(now)
        _buckets[user_id] = hits


def current_user(authorization: str = Header("")) -> sqlite3.Row:
    token = authorization.split(" ", 1)[-1].strip()  # "Bearer sk-.." 或 "Key sk-.."
    if not token:
        raise HTTPException(401, "missing api key")
    with db() as c:
        u = c.execute(
            "SELECT u.* FROM api_keys k JOIN users u ON u.id=k.user_id WHERE k.key_hash=? AND k.revoked=0",
            (hash_key(token),),
        ).fetchone()
    if not u:
        raise HTTPException(401, "invalid api key")
    return u


def model_entry(model: str, upstream: str) -> dict:
    m = MODELS.get(model)
    if not m or m["upstream"] != upstream:
        raise HTTPException(404, f"model {model!r} is not offered on /{upstream}")
    if not UPSTREAMS[upstream]["key"]:
        raise HTTPException(503, f"upstream {upstream} is not configured on this relay")
    return m


def _up_headers(upstream: str, extra: dict | None = None) -> dict:
    h = {"Authorization": f"Bearer {UPSTREAMS[upstream]['key']}", "Content-Type": "application/json"}
    return {**h, **(extra or {})}


async def _forward(method: str, upstream: str, path: str, *, json_body=None, headers=None) -> httpx.Response:
    t0 = time.time()
    try:
        r = await client.request(method, UPSTREAMS[upstream]["base"] + path, json=json_body,
                                 headers=_up_headers(upstream, headers))
        log.info("upstream %s %s %s -> %s in %.1fs", upstream, method, path, r.status_code, time.time() - t0)
        if r.status_code >= 400:
            log.warning("upstream error body: %s", r.text[:500])
        return r
    except httpx.HTTPError as e:
        log.warning("upstream %s %s %s failed after %.1fs: %r", upstream, method, path, time.time() - t0, e)
        # 不抛异常而是返回 502 响应，让调用方走“上游失败 → 退款”的同一条路
        return httpx.Response(502, json={"error": f"upstream unreachable: {e}"})


def _relay(r: httpx.Response) -> JSONResponse:
    try:
        body = r.json()
    except ValueError:
        body = {"error": r.text}
    return JSONResponse(body, status_code=r.status_code)


def _record_job(task_id: str, upstream: str, user_id: int, model: str, cost: int):
    with db() as c:
        c.execute("INSERT INTO jobs(task_id,upstream,user_id,model,cost,created) VALUES(?,?,?,?,?,?)",
                  (task_id, upstream, user_id, model, cost, time.time()))


def _own_job(task_id: str, upstream: str, u) -> sqlite3.Row:
    with db() as c:
        j = c.execute("SELECT * FROM jobs WHERE task_id=? AND upstream=? AND user_id=?",
                      (task_id, upstream, u["id"])).fetchone()
    if not j:
        raise HTTPException(404, "no such task")
    return j


def _settle(job: sqlite3.Row, outcome: str):
    """任务到终态时结算一次：成功 → 保留扣费；失败/取消 → 全额退款。重复查询不会重复退。"""
    with db() as c:
        if c.execute("UPDATE jobs SET settled=? WHERE task_id=? AND settled IS NULL",
                     (outcome, job["task_id"])).rowcount and outcome != "succeeded":
            _book(c, job["user_id"], job["cost"], f"refund: {outcome} {job['task_id']}")


# ---------- 账户与密钥（仿 fal keys create/list/revoke） ----------
class SignUp(BaseModel):
    email: str


def _new_key(c, user_id: int, description: str) -> tuple[str, str]:
    key = "sk-" + secrets.token_urlsafe(32)
    key_id = "key_" + secrets.token_hex(6)
    c.execute("INSERT INTO api_keys(id,user_id,key_hash,hint,description,created) VALUES(?,?,?,?,?,?)",
              (key_id, user_id, hash_key(key), key[:6] + "…" + key[-4:], description, time.time()))
    return key_id, key


@app.post("/v1/register")
def register(body: SignUp):
    try:
        with db() as c:
            uid = c.execute("INSERT INTO users(email,balance,created) VALUES(?,0,?)",
                            (body.email.lower(), time.time())).lastrowid
            _book(c, uid, SIGNUP_CREDITS, "signup")
            key_id, key = _new_key(c, uid, "default")
    except sqlite3.IntegrityError:
        raise HTTPException(409, "email already registered")
    return {"api_key": key, "key_id": key_id, "balance": SIGNUP_CREDITS, "note": "密钥只显示这一次"}


@app.get("/v1/me")
def me(u=Depends(current_user)):
    return {"email": u["email"], "balance": u["balance"], "unit": "cents"}


class KeyCreate(BaseModel):
    description: str = ""


@app.post("/v1/keys")
def keys_create(body: KeyCreate, u=Depends(current_user)):
    with db() as c:
        key_id, key = _new_key(c, u["id"], body.description)
    return {"key_id": key_id, "api_key": key}


@app.get("/v1/keys")
def keys_list(u=Depends(current_user)):
    with db() as c:
        rows = c.execute("SELECT id,hint,description,revoked,created FROM api_keys WHERE user_id=? ORDER BY created",
                         (u["id"],)).fetchall()
    return {"keys": [dict(r) for r in rows]}


@app.delete("/v1/keys/{key_id}")
def keys_revoke(key_id: str, u=Depends(current_user)):
    with db() as c:
        n = c.execute("UPDATE api_keys SET revoked=1 WHERE id=? AND user_id=?", (key_id, u["id"])).rowcount
    if not n:
        raise HTTPException(404, "no such key")
    return {"revoked": key_id}


@app.get("/v1/models")
def models():
    return CATALOG


@app.get("/v1/jobs/{task_id}")
def job_info(task_id: str, u=Depends(current_user)):
    with db() as c:
        j = c.execute("SELECT task_id,upstream,model,cost,settled,created FROM jobs WHERE task_id=? AND user_id=?",
                      (task_id, u["id"])).fetchone()
    if not j:
        raise HTTPException(404, "no such task")
    return dict(j)


class TopUp(BaseModel):
    email: str
    amount: int


@app.post("/v1/admin/topup")
def topup(body: TopUp, x_admin_token: str = Header("")):
    if not ADMIN_TOKEN or not secrets.compare_digest(x_admin_token, ADMIN_TOKEN):
        raise HTTPException(403, "forbidden")
    with db() as c:
        u = c.execute("SELECT id FROM users WHERE email=?", (body.email.lower(),)).fetchone()
        if not u:
            raise HTTPException(404, "no such user")
        _book(c, u["id"], body.amount, "topup")
        bal = c.execute("SELECT balance FROM users WHERE id=?", (u["id"],)).fetchone()[0]
    return {"balance": bal}


# ---------- 火山方舟兼容：/ark/api/v3/... ----------
@app.post("/ark/api/v3/images/generations")
async def ark_image(request: Request, u=Depends(current_user)):
    body = await request.json()
    m = model_entry(body.get("model", ""), "ark")
    n = max(1, int(body.get("n") or 1))
    price = m["price"]
    rate_limit(u["id"])
    charge(u["id"], price * n, f"ark image {m['id']} x{n}")
    with charged(u["id"], price * n):
        r = await _forward("POST", "ark", "/images/generations", json_body=body)
        if r.status_code >= 400:
            refund(u["id"], price * n, f"upstream {r.status_code}")
            return _relay(r)
        got = len((r.json() or {}).get("data") or [])
    refund(u["id"], price * (n - got), "fewer images than requested")  # 只为真正拿到的图付费
    return _relay(r)


@app.post("/ark/api/v3/contents/generations/tasks")
async def ark_task_create(request: Request, u=Depends(current_user)):
    body = await request.json()
    m = model_entry(body.get("model", ""), "ark")
    rate_limit(u["id"])
    charge(u["id"], m["price"], f"ark video {m['id']}")
    with charged(u["id"], m["price"]):
        r = await _forward("POST", "ark", "/contents/generations/tasks", json_body=body)
        task_id = (r.json() or {}).get("id") if r.status_code < 400 else None
    if not task_id:
        refund(u["id"], m["price"], f"upstream {r.status_code}")
        return _relay(r)
    _record_job(task_id, "ark", u["id"], m["id"], m["price"])
    return _relay(r)


@app.get("/ark/api/v3/contents/generations/tasks/{task_id}")
async def ark_task_get(task_id: str, u=Depends(current_user)):
    j = _own_job(task_id, "ark", u)
    r = await _forward("GET", "ark", f"/contents/generations/tasks/{task_id}")
    if r.status_code < 400:
        status = str((r.json() or {}).get("status", "")).lower()
        if status in ("succeeded", "failed", "cancelled", "expired"):
            _settle(j, status)
    return _relay(r)


@app.delete("/ark/api/v3/contents/generations/tasks/{task_id}")
async def ark_task_cancel(task_id: str, u=Depends(current_user)):
    j = _own_job(task_id, "ark", u)
    r = await _forward("DELETE", "ark", f"/contents/generations/tasks/{task_id}")
    if r.status_code < 400:
        _settle(j, "cancelled")
    return _relay(r)


# ---------- 阿里百炼兼容：/dashscope/api/v1/... ----------
_DS_PATH = "/services/aigc/multimodal-generation/generation"


@app.post("/dashscope/api/v1" + _DS_PATH)
async def ds_generate(request: Request, u=Depends(current_user),
                      x_dashscope_async: str = Header("", alias="X-DashScope-Async")):
    body = await request.json()
    m = model_entry(body.get("model", ""), "dashscope")
    n = max(1, int((body.get("parameters") or {}).get("n") or 1))
    cost = m["price"] * n
    rate_limit(u["id"])
    charge(u["id"], cost, f"dashscope image {m['id']} x{n}")
    is_async = x_dashscope_async.lower() == "enable"
    with charged(u["id"], cost):
        r = await _forward("POST", "dashscope", _DS_PATH, json_body=body,
                           headers={"X-DashScope-Async": "enable"} if is_async else None)
        data = r.json() if r.status_code < 400 else {}
    if is_async:
        task_id = (data.get("output") or {}).get("task_id")
        if not task_id:
            refund(u["id"], cost, f"upstream {r.status_code}")
        else:
            _record_job(task_id, "dashscope", u["id"], m["id"], cost)
        return _relay(r)
    if r.status_code >= 400 or not _ds_images(data):
        refund(u["id"], cost, f"upstream {r.status_code} / no image")  # 被拒的提示词也会 200 + 空结果
    return _relay(r)


@app.get("/dashscope/api/v1/tasks/{task_id}")
async def ds_task(task_id: str, u=Depends(current_user)):
    j = _own_job(task_id, "dashscope", u)
    r = await _forward("GET", "dashscope", f"/tasks/{task_id}")
    if r.status_code < 400:
        status = str(((r.json() or {}).get("output") or {}).get("task_status", "")).lower()
        if status in ("succeeded", "failed", "canceled", "cancelled", "unknown"):
            _settle(j, "succeeded" if status == "succeeded" else "failed")
    return _relay(r)


def _ds_images(body: dict) -> int:
    return sum(1 for ch in (body.get("output") or {}).get("choices") or []
               for b in (ch.get("message") or {}).get("content") or [] if b.get("image"))


# ---------- 本地测试模式：只在 RELAY_LOCAL_TEST=1 且请求来自本机时开放 ----------
# 测试页 /test 用它在运行时填入上游密钥（只放内存，不写文件，关掉服务就没了）并开一个带测试额度的账号。
LOCAL_TEST = os.environ.get("RELAY_LOCAL_TEST") == "1"
TEST_EMAIL = "local-test@localhost"


def local_only(request: Request):
    if not LOCAL_TEST or (request.client and request.client.host) not in ("127.0.0.1", "::1", "localhost"):
        raise HTTPException(404, "not found")


class UpstreamKeys(BaseModel):
    ark_key: str = ""
    dashscope_key: str = ""


@app.get("/test", dependencies=[Depends(local_only)])
def test_page():
    return FileResponse(Path(__file__).with_name("test.html"))


@app.get("/v1/local/status", dependencies=[Depends(local_only)])
def local_status():
    return {name: bool(u["key"]) for name, u in UPSTREAMS.items()}


@app.post("/v1/local/upstream", dependencies=[Depends(local_only)])
def local_set_upstream(body: UpstreamKeys):
    if body.ark_key.strip():
        UPSTREAMS["ark"]["key"] = body.ark_key.strip()
    if body.dashscope_key.strip():
        UPSTREAMS["dashscope"]["key"] = body.dashscope_key.strip()
    return local_status()


@app.post("/v1/local/test-account", dependencies=[Depends(local_only)])
def local_test_account():
    """每次调用都发一把新的测试密钥，并把测试账号余额补到 100 元。"""
    with db() as c:
        u = c.execute("SELECT id, balance FROM users WHERE email=?", (TEST_EMAIL,)).fetchone()
        uid = u["id"] if u else c.execute("INSERT INTO users(email,balance,created) VALUES(?,0,?)",
                                          (TEST_EMAIL, time.time())).lastrowid
        bal = u["balance"] if u else 0
        if bal < 10000:
            _book(c, uid, 10000 - bal, "local test credit")
        _, key = _new_key(c, uid, "local test page")
    return {"api_key": key, "balance": 10000}


class SaveReq(BaseModel):
    urls: list[str]
    stem: str = "result"


@app.post("/v1/local/save", dependencies=[Depends(local_only)])
async def local_save(body: SaveReq):
    """测试页生成完后，把结果从上游 CDN 下载到本机 outputs/ 目录，返回保存路径。"""
    out = Path(__file__).with_name("outputs")
    out.mkdir(exist_ok=True)
    stem = "".join(ch if ch.isalnum() or ch in "-_." else "_" for ch in body.stem)[:80]
    saved = []
    async with httpx.AsyncClient(timeout=300, follow_redirects=True, trust_env=USE_PROXY) as h:
        for i, url in enumerate(body.urls):
            if not url.startswith(("https://", "http://")):
                continue
            r = await h.get(url)
            r.raise_for_status()
            ctype = r.headers.get("content-type", "").split(";")[0]
            ext = {"image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp", "video/mp4": ".mp4"}.get(ctype) \
                or Path(url.split("?")[0]).suffix or ".bin"
            p = out / f"{time.strftime('%Y%m%d-%H%M%S')}_{stem}_{i}{ext}"
            p.write_bytes(r.content)
            saved.append(str(p.resolve()))
    return {"saved": saved}
