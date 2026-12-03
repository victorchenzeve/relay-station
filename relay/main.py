"""轻量化中转站 v0.3

- 账户：邮箱+密码注册登录（网页控制台用），API 密钥 sk-...（调用接口用）
- 统一接口：OpenAI 兼容 /v1/images/generations、/v1/videos（异步）
- 原生透传：/ark/api/v3/...（火山方舟）、/dashscope/api/v1/...（阿里百炼），格式和官方一致
- 渠道：同一模型多把上游密钥，负载均衡 + 失败自动切换（relay/channels.py）
- 计费：图片按张×分辨率档，视频按秒×分辨率（relay/pricing.py）；预扣，失败/取消/少出图自动退
- 限流：内存或 Redis（relay/ratelimit.py）
- 支付：统一接口 + 模拟支付（relay/payments.py）
- 控制台：/console
"""
import base64
import json
import logging
import os
import re
import secrets
import time
from pathlib import Path

import httpx
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel

from . import channels, db as dbm, payments, pricing
from .db import book, db, sha
from .ratelimit import rate_limit
from .upstreams import DEFAULT_BASES, USE_PROXY

ROOT = dbm.ROOT
ADMIN_TOKEN = os.environ.get("ADMIN_TOKEN", "")
ADMIN_EMAIL = os.environ.get("ADMIN_EMAIL", "").lower()
SIGNUP_CREDITS = int(os.environ.get("SIGNUP_CREDITS", "100"))
SESSION_DAYS = 7
LOCAL_TEST = os.environ.get("RELAY_LOCAL_TEST") == "1"
TEST_EMAIL = "local-test@localhost"

log = logging.getLogger("relay")
if LOCAL_TEST:
    try:
        _fh = logging.FileHandler(ROOT / "relay-test.log", encoding="utf-8")
    except OSError:  # 日志文件被别的窗口占着时，不写文件日志，服务照常启动
        _fh = None
    if _fh:
        _fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
        for _n in ("relay", "uvicorn.error", "uvicorn.access"):
            logging.getLogger(_n).addHandler(_fh)
logging.getLogger("relay").setLevel(logging.INFO)

dbm.init()
if LOCAL_TEST:
    # 测试页填的上游密钥只在这次运行期间有效：每次启动先删掉上次留下的
    with db() as _c:
        _c.execute("DELETE FROM channels WHERE name LIKE 'local-test-%'")
app = FastAPI(title="Relay", version="0.3")


# ======================= 鉴权 =======================
def _password_hash(pw: str, salt: str | None = None) -> str:
    salt = salt or secrets.token_hex(8)
    import hashlib

    return salt + "$" + hashlib.pbkdf2_hmac("sha256", pw.encode(), salt.encode(), 200_000).hex()


def _password_ok(pw: str, stored: str | None) -> bool:
    if not stored or "$" not in stored:
        return False
    return secrets.compare_digest(_password_hash(pw, stored.split("$", 1)[0]), stored)


def current_user(authorization: str = Header("")):
    token = authorization.split(" ", 1)[-1].strip()
    if not token:
        raise HTTPException(401, "missing api key")
    with db() as c:
        if token.startswith("sk-"):
            u = c.execute("SELECT u.* FROM api_keys k JOIN users u ON u.id=k.user_id "
                          "WHERE k.key_hash=? AND k.revoked=0", (sha(token),)).fetchone()
        else:
            u = c.execute("SELECT u.* FROM sessions s JOIN users u ON u.id=s.user_id "
                          "WHERE s.token_hash=? AND s.expires>?", (sha(token), time.time())).fetchone()
    if not u:
        raise HTTPException(401, "invalid api key")
    if u["disabled"]:
        raise HTTPException(403, "account disabled")
    return u


def require_admin(authorization: str = Header(""), x_admin_token: str = Header("")):
    if ADMIN_TOKEN and x_admin_token and secrets.compare_digest(x_admin_token, ADMIN_TOKEN):
        return None
    u = current_user(authorization)
    if u["role"] != "admin":
        raise HTTPException(403, "admin only")
    return u


# ======================= 计费工具 =======================
def model_entry(model: str, upstream: str | None = None, kind: str | None = None) -> dict:
    with db() as c:
        m = c.execute("SELECT * FROM models WHERE id=? AND enabled=1", (model,)).fetchone()
    if not m or (upstream and m["upstream"] != upstream) or (kind and m["kind"] != kind):
        raise HTTPException(404, f"model {model!r} is not available here")
    return {**dict(m), "pricing": json.loads(m["pricing"])}


def charge(user_id: int, amount: int, reason: str, model: str):
    with db() as c:
        if c.execute("UPDATE users SET balance=balance-? WHERE id=? AND balance>=?",
                     (amount, user_id, amount)).rowcount == 0:
            raise HTTPException(402, "insufficient balance")
        c.execute("INSERT INTO ledger(user_id,delta,reason,model,ts) VALUES(?,?,?,?,?)",
                  (user_id, -amount, reason, model, time.time()))


def refund(user_id: int, amount: int, reason: str, model: str | None = None):
    if amount > 0:
        with db() as c:
            book(c, user_id, amount, "refund: " + reason, model)


class charged:
    """预扣之后中转站自己出了任何异常（包括客户端断开），自动退款再把错误抛出去。"""

    def __init__(self, user_id: int, amount: int, model: str):
        self.user_id, self.amount, self.model = user_id, amount, model

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        if exc_type is not None:
            log.warning("request failed after charge (%s); refunding %s", exc_type.__name__, self.amount)
            refund(self.user_id, self.amount, f"relay error {exc_type.__name__}", self.model)
        return False


def _json(r: httpx.Response) -> dict:
    try:
        return r.json() or {}
    except ValueError:
        return {}


def _relay(r: httpx.Response) -> JSONResponse:
    body = _json(r) or {"error": {"message": r.text[:500]}}
    return JSONResponse(body, status_code=r.status_code)


async def billed_sync(u, m: dict, cost: int, n: int, path: str, body: dict, count_fn, headers=None):
    """同步出图：预扣 cost（n 张），按实际拿到的张数结算。返回 (上游响应, 拿到张数)。"""
    rate_limit(u["id"])
    charge(u["id"], cost, f"{m['upstream']} image {m['id']} x{n}", m["id"])
    with charged(u["id"], cost, m["id"]):
        r, ch = await channels.call(m["upstream"], m["id"], "POST", path, json_body=body, headers=headers)
        got = count_fn(_json(r)) if r.status_code < 400 else 0
    unit = cost // n
    refund(u["id"], cost - unit * min(got, n), f"got {got}/{n} ({r.status_code})", m["id"])
    return r, got


async def billed_task(u, m: dict, cost: int, path: str, body: dict, id_fn, headers=None):
    """异步任务：预扣，拿到任务号就记账；上游没接单就退款。返回 (上游响应, 任务号)。"""
    rate_limit(u["id"])
    charge(u["id"], cost, f"{m['upstream']} {m['kind']} {m['id']}", m["id"])
    with charged(u["id"], cost, m["id"]):
        r, ch = await channels.call(m["upstream"], m["id"], "POST", path, json_body=body, headers=headers)
        task_id = id_fn(_json(r)) if r.status_code < 400 else None
    if not task_id:
        refund(u["id"], cost, f"upstream {r.status_code}", m["id"])
        return r, None
    with db() as c:
        c.execute("INSERT INTO jobs(task_id,upstream,user_id,model,channel_id,cost,created) VALUES(?,?,?,?,?,?,?)",
                  (task_id, m["upstream"], u["id"], m["id"], ch, cost, time.time()))
    return r, task_id


def own_job(task_id: str, u, upstream: str | None = None):
    with db() as c:
        j = c.execute("SELECT * FROM jobs WHERE task_id=? AND user_id=?", (task_id, u["id"])).fetchone()
    if not j or (upstream and j["upstream"] != upstream):
        raise HTTPException(404, "no such task")
    return j


def settle(job, outcome: str):
    """任务到终态时结算一次：成功保留扣费，失败/取消/过期全额退。"""
    with db() as c:
        if c.execute("UPDATE jobs SET settled=? WHERE task_id=? AND settled IS NULL",
                     (outcome, job["task_id"])).rowcount and outcome != "succeeded":
            book(c, job["user_id"], job["cost"], f"refund: {outcome} {job['task_id']}", job["model"])


ARK_FINAL = {"succeeded", "failed", "cancelled", "expired"}


async def poll_ark(job):
    r, _ = await channels.call("ark", job["model"], "GET", f"/contents/generations/tasks/{job['task_id']}",
                               channel_id=job["channel_id"])
    data = _json(r)
    if r.status_code < 400:
        st = str(data.get("status", "")).lower()
        if st in ARK_FINAL:
            settle(job, st)
    return r, data


# ======================= 上游参数解析 =======================
_FLAG = re.compile(r"--(resolution|rs|duration|dur)\s+(\S+)")


def ark_video_params(m: dict, body: dict) -> tuple[int, str]:
    """方舟视频的时长/分辨率可以写在顶层字段，也可以写在提示词里的 --duration/--resolution 参数。"""
    sec, res = body.get("duration"), body.get("resolution")
    for block in body.get("content") or []:
        if block.get("type") == "text":
            for k, v in _FLAG.findall(block.get("text", "")):
                if k in ("duration", "dur"):
                    sec = sec or v
                else:
                    res = res or v
    return pricing.video_params(m["pricing"], sec, res)


def ds_images(body: dict) -> list[str]:
    return [b["image"] for ch in (body.get("output") or {}).get("choices") or []
            for b in (ch.get("message") or {}).get("content") or [] if b.get("image")]


# ======================= 账户 =======================
class SignUp(BaseModel):
    email: str
    password: str = ""


class Login(BaseModel):
    email: str
    password: str


def _new_key(c, user_id: int, description: str) -> tuple[str, str]:
    key = "sk-" + secrets.token_urlsafe(32)
    key_id = "key_" + secrets.token_hex(6)
    c.execute("INSERT INTO api_keys(id,user_id,key_hash,hint,description,created) VALUES(?,?,?,?,?,?)",
              (key_id, user_id, sha(key), key[:6] + "…" + key[-4:], description, time.time()))
    return key_id, key


def _new_session(c, user_id: int) -> str:
    tok = "ss-" + secrets.token_urlsafe(32)
    c.execute("INSERT INTO sessions(token_hash,user_id,expires) VALUES(?,?,?)",
              (sha(tok), user_id, time.time() + SESSION_DAYS * 86400))
    return tok


@app.post("/v1/register")
def register(body: SignUp):
    email = body.email.strip().lower()
    if not re.fullmatch(r"[^@\s]+@[^@\s]+", email):
        raise HTTPException(400, "邮箱格式不对")
    if body.password and len(body.password) < 8:
        raise HTTPException(400, "密码至少 8 位")
    try:
        with db() as c:
            # 还没有管理员时，这个注册的人就是管理员（全新安装时就是第一个用户）
            first = not c.execute("SELECT 1 FROM users WHERE role='admin' AND email!=?", (TEST_EMAIL,)).fetchone()
            role = "admin" if (first or (ADMIN_EMAIL and email == ADMIN_EMAIL)) else "user"
            uid = c.execute("INSERT INTO users(email,password_hash,role,balance,created) VALUES(?,?,?,0,?)",
                            (email, _password_hash(body.password) if body.password else None, role,
                             time.time())).lastrowid
            book(c, uid, SIGNUP_CREDITS, "signup")
            key_id, key = _new_key(c, uid, "default")
            session = _new_session(c, uid) if body.password else None
    except Exception as e:
        if "UNIQUE" in str(e):
            raise HTTPException(409, "email already registered")
        raise
    return {"api_key": key, "key_id": key_id, "balance": SIGNUP_CREDITS, "role": role,
            "session": session, "note": "密钥只显示这一次"}


@app.post("/v1/login")
def login(body: Login):
    with db() as c:
        u = c.execute("SELECT * FROM users WHERE email=?", (body.email.strip().lower(),)).fetchone()
        if not u or not _password_ok(body.password, u["password_hash"]):
            raise HTTPException(401, "邮箱或密码不对")
        if u["disabled"]:
            raise HTTPException(403, "account disabled")
        return {"session": _new_session(c, u["id"]), "role": u["role"]}


@app.post("/v1/logout")
def logout(authorization: str = Header("")):
    with db() as c:
        c.execute("DELETE FROM sessions WHERE token_hash=?", (sha(authorization.split(" ", 1)[-1].strip()),))
    return {"ok": True}


@app.get("/v1/me")
def me(u=Depends(current_user)):
    return {"email": u["email"], "role": u["role"], "balance": u["balance"], "unit": "cents"}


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
        if not c.execute("UPDATE api_keys SET revoked=1 WHERE id=? AND user_id=?", (key_id, u["id"])).rowcount:
            raise HTTPException(404, "no such key")
    return {"revoked": key_id}


@app.get("/v1/usage")
def usage(limit: int = 100, u=Depends(current_user)):
    with db() as c:
        rows = c.execute("SELECT id,delta,reason,model,ts FROM ledger WHERE user_id=? ORDER BY id DESC LIMIT ?",
                         (u["id"], min(limit, 1000))).fetchall()
    return {"items": [dict(r) for r in rows]}


@app.get("/v1/models")
def models_list():
    with db() as c:
        rows = c.execute("SELECT * FROM models WHERE enabled=1 ORDER BY kind, id").fetchall()
    out = []
    for r in rows:
        p = json.loads(r["pricing"])
        out.append({"id": r["id"], "upstream": r["upstream"], "kind": r["kind"], "pricing": p,
                    "price_text": pricing.describe(r["kind"], p),
                    "price": p.get("base") or min(p.get("rates", {"_": 0}).values())})
    # data：OpenAI 兼容的模型列表；models：带价格的完整信息（relay 命令行和控制台用）
    return {"object": "list", "data": [{"id": m["id"], "object": "model", "owned_by": m["upstream"]} for m in out],
            "models": out, "unit": "cents"}


@app.get("/v1/jobs/{task_id}")
def job_info(task_id: str, u=Depends(current_user)):
    j = own_job(task_id, u)
    return {k: j[k] for k in ("task_id", "upstream", "model", "cost", "settled", "created")}


# ======================= OpenAI 兼容：图片 =======================
class ImageReq(BaseModel):
    model: str
    prompt: str
    n: int = 1
    size: str | None = None
    response_format: str = "url"
    image: list[str] | str | None = None  # 扩展：参考图（URL 或 data URL），用于改图
    seed: int | None = None


@app.post("/v1/images/generations")
async def openai_images(req: ImageReq, u=Depends(current_user)):
    m = model_entry(req.model, kind="image")
    n = max(1, min(req.n, 4))
    cost = pricing.image_cost(m["pricing"], req.size, 1) * n
    refs = [req.image] if isinstance(req.image, str) else (req.image or [])
    if m["upstream"] == "ark":
        body = {"model": m["id"], "prompt": req.prompt, "n": n,
                "response_format": "b64_json" if req.response_format == "b64_json" else "url"}
        if req.size:
            body["size"] = req.size
        if req.seed is not None:
            body["seed"] = req.seed
        if refs:
            body["image"] = refs[0] if len(refs) == 1 else refs
        r, got = await billed_sync(u, m, cost, n, "/images/generations", body, lambda d: len(d.get("data") or []))
        if r.status_code >= 400:
            return _relay(r)
        items = [{k: d[k] for k in ("url", "b64_json") if d.get(k)} for d in _json(r).get("data") or []]
    else:
        params = {k: v for k, v in (("size", req.size and req.size.replace("x", "*")),
                                    ("n", n if n > 1 else None), ("seed", req.seed)) if v is not None}
        body = {"model": m["id"], "input": {"messages": [{"role": "user", "content":
                [{"image": x} for x in refs] + [{"text": req.prompt}]}]}}
        if params:
            body["parameters"] = params
        r, got = await billed_sync(u, m, cost, n, "/services/aigc/multimodal-generation/generation", body,
                                   lambda d: len(ds_images(d)))
        if r.status_code >= 400:
            return _relay(r)
        items = [{"url": x} for x in ds_images(_json(r))]
        if req.response_format == "b64_json":
            async with httpx.AsyncClient(timeout=120, trust_env=USE_PROXY) as h:
                items = [{"b64_json": base64.b64encode((await h.get(i["url"])).content).decode()} for i in items]
    if not items:
        return JSONResponse({"error": {"message": "上游没有返回图片（可能提示词被拒），费用已退回",
                                       "type": "upstream_empty"}}, status_code=422)
    return {"created": int(time.time()), "data": items}


# ======================= OpenAI 兼容：视频（异步任务） =======================
class VideoReq(BaseModel):
    model: str
    prompt: str
    seconds: int | str | None = None
    size: str | None = None  # "720p" 或 "1280x720"
    input_reference: str | None = None  # 首帧图（URL 或 data URL）


def _res_from_size(size: str | None) -> str | None:
    if not size:
        return None
    if re.fullmatch(r"\d+p", size.lower()):
        return size.lower()
    mm = re.fullmatch(r"(\d+)\s*[x*]\s*(\d+)", size.lower())
    if not mm:
        raise HTTPException(400, f"无法识别的尺寸：{size}")
    short = min(int(mm.group(1)), int(mm.group(2)))
    return "480p" if short <= 480 else "720p" if short <= 720 else "1080p"


def _video_obj(job, status: str, data: dict | None = None) -> dict:
    out = {"id": job["task_id"], "object": "video", "model": job["model"], "status": status,
           "created_at": int(job["created"])}
    if data:
        if url := (data.get("content") or {}).get("video_url"):
            out["video_url"] = url
        if err := data.get("error"):
            out["error"] = err
    return out


_ARK2OAI = {"queued": "queued", "running": "in_progress", "succeeded": "completed",
            "failed": "failed", "cancelled": "cancelled", "expired": "failed"}


@app.post("/v1/videos")
async def openai_video_create(req: VideoReq, u=Depends(current_user)):
    m = model_entry(req.model, kind="video")
    if m["upstream"] != "ark":
        raise HTTPException(400, "这个视频模型暂不支持统一接口")
    sec, res = pricing.video_params(m["pricing"], req.seconds, _res_from_size(req.size))
    cost = pricing.video_cost(m["pricing"], sec, res)
    content = [{"type": "text", "text": f"{req.prompt} --resolution {res} --duration {sec}"}]
    if req.input_reference:
        content.append({"type": "image_url", "image_url": {"url": req.input_reference}})
    r, task_id = await billed_task(u, m, cost, "/contents/generations/tasks", {"model": m["id"], "content": content},
                                   lambda d: d.get("id"))
    if not task_id:
        return _relay(r)
    job = own_job(task_id, u)
    return {**_video_obj(job, "queued"), "seconds": str(sec), "size": res, "cost": cost}


@app.get("/v1/videos/{video_id}")
async def openai_video_get(video_id: str, u=Depends(current_user)):
    job = own_job(video_id, u, "ark")
    r, data = await poll_ark(job)
    if r.status_code >= 400:
        return _relay(r)
    return _video_obj(job, _ARK2OAI.get(str(data.get("status", "")).lower(), "in_progress"), data)


@app.get("/v1/videos/{video_id}/content")
async def openai_video_content(video_id: str, u=Depends(current_user)):
    job = own_job(video_id, u, "ark")
    r, data = await poll_ark(job)
    url = (data.get("content") or {}).get("video_url")
    if not url:
        raise HTTPException(409, "视频还没生成好")
    return RedirectResponse(url, status_code=302)


@app.delete("/v1/videos/{video_id}")
async def openai_video_cancel(video_id: str, u=Depends(current_user)):
    job = own_job(video_id, u, "ark")
    r, _ = await channels.call("ark", job["model"], "DELETE", f"/contents/generations/tasks/{video_id}",
                               channel_id=job["channel_id"])
    if r.status_code < 400:
        settle(job, "cancelled")
    return _video_obj(job, "cancelled")


# ======================= 原生透传：火山方舟 =======================
@app.post("/ark/api/v3/images/generations")
async def ark_image(request: Request, u=Depends(current_user)):
    body = await request.json()
    m = model_entry(body.get("model", ""), "ark", "image")
    n = max(1, int(body.get("n") or 1))
    cost = pricing.image_cost(m["pricing"], body.get("size"), 1) * n
    r, _ = await billed_sync(u, m, cost, n, "/images/generations", body, lambda d: len(d.get("data") or []))
    return _relay(r)


@app.post("/ark/api/v3/contents/generations/tasks")
async def ark_task_create(request: Request, u=Depends(current_user)):
    body = await request.json()
    m = model_entry(body.get("model", ""), "ark", "video")
    sec, res = ark_video_params(m, body)
    r, _ = await billed_task(u, m, pricing.video_cost(m["pricing"], sec, res), "/contents/generations/tasks",
                             body, lambda d: d.get("id"))
    return _relay(r)


@app.get("/ark/api/v3/contents/generations/tasks/{task_id}")
async def ark_task_get(task_id: str, u=Depends(current_user)):
    r, _ = await poll_ark(own_job(task_id, u, "ark"))
    return _relay(r)


@app.delete("/ark/api/v3/contents/generations/tasks/{task_id}")
async def ark_task_cancel(task_id: str, u=Depends(current_user)):
    j = own_job(task_id, u, "ark")
    r, _ = await channels.call("ark", j["model"], "DELETE", f"/contents/generations/tasks/{task_id}",
                               channel_id=j["channel_id"])
    if r.status_code < 400:
        settle(j, "cancelled")
    return _relay(r)


# ======================= 原生透传：阿里百炼 =======================
_DS_PATH = "/services/aigc/multimodal-generation/generation"


@app.post("/dashscope/api/v1" + _DS_PATH)
async def ds_generate(request: Request, u=Depends(current_user),
                      x_dashscope_async: str = Header("", alias="X-DashScope-Async")):
    body = await request.json()
    m = model_entry(body.get("model", ""), "dashscope", "image")
    params = body.get("parameters") or {}
    n = max(1, int(params.get("n") or 1))
    cost = pricing.image_cost(m["pricing"], params.get("size"), 1) * n
    if x_dashscope_async.lower() == "enable":
        r, _ = await billed_task(u, m, cost, _DS_PATH, body, lambda d: (d.get("output") or {}).get("task_id"),
                                 headers={"X-DashScope-Async": "enable"})
        return _relay(r)
    r, _ = await billed_sync(u, m, cost, n, _DS_PATH, body, lambda d: len(ds_images(d)))
    return _relay(r)


@app.get("/dashscope/api/v1/tasks/{task_id}")
async def ds_task(task_id: str, u=Depends(current_user)):
    j = own_job(task_id, u, "dashscope")
    r, _ = await channels.call("dashscope", j["model"], "GET", f"/tasks/{task_id}", channel_id=j["channel_id"])
    if r.status_code < 400:
        st = str((_json(r).get("output") or {}).get("task_status", "")).lower()
        if st in ("succeeded", "failed", "canceled", "cancelled", "unknown"):
            settle(j, "succeeded" if st == "succeeded" else "failed")
    return _relay(r)


# ======================= 支付 =======================
class OrderReq(BaseModel):
    amount: int  # 分
    provider: str = "mock"


@app.get("/v1/pay/providers")
def pay_providers():
    return {"providers": list(payments.PROVIDERS)}


@app.post("/v1/pay/orders")
def pay_create(body: OrderReq, request: Request, u=Depends(current_user)):
    p = payments.PROVIDERS.get(body.provider)
    if not p:
        raise HTTPException(400, f"支付方式 {body.provider} 未开通")
    if not 100 <= body.amount <= 10_000_00:
        raise HTTPException(400, "充值金额需在 1–10000 元之间")
    order = {"id": "ord_" + secrets.token_hex(8), "amount": body.amount}
    with db() as c:
        c.execute("INSERT INTO orders(id,user_id,amount,provider,created) VALUES(?,?,?,?,?)",
                  (order["id"], u["id"], body.amount, p.name, time.time()))
    return {"order_id": order["id"], "amount": body.amount, **p.create(order, str(request.base_url).rstrip("/"))}


@app.get("/v1/pay/orders")
def pay_list(u=Depends(current_user)):
    with db() as c:
        rows = c.execute("SELECT id,amount,provider,status,created,paid FROM orders WHERE user_id=? "
                         "ORDER BY created DESC LIMIT 50", (u["id"],)).fetchall()
    return {"orders": [dict(r) for r in rows]}


@app.post("/v1/pay/webhook/{provider}")
async def pay_webhook(provider: str, request: Request):
    p = payments.PROVIDERS.get(provider)
    if not p:
        raise HTTPException(404, "unknown provider")
    res = await p.verify(request)
    if not res:
        raise HTTPException(400, "bad signature")
    order_id, ref = res
    with db() as c:
        o = c.execute("SELECT * FROM orders WHERE id=? AND provider=?", (order_id, provider)).fetchone()
        if not o:
            raise HTTPException(404, "no such order")
        # 只入账一次：重复回调不会重复加钱
        if c.execute("UPDATE orders SET status='paid', paid=?, provider_ref=? WHERE id=? AND status='pending'",
                     (time.time(), ref, order_id)).rowcount:
            book(c, o["user_id"], o["amount"], f"topup order {order_id}")
    return {"ok": True}


@app.get("/pay/mock/{order_id}", response_class=HTMLResponse)
def pay_mock_page(order_id: str, sig: str):
    if "mock" not in payments.PROVIDERS:
        raise HTTPException(404, "not found")
    with db() as c:
        o = c.execute("SELECT amount,status FROM orders WHERE id=?", (order_id,)).fetchone()
    if not o:
        raise HTTPException(404, "no such order")
    return f"""<!doctype html><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1">
<title>模拟支付</title><body style="font-family:system-ui;max-width:420px;margin:60px auto;padding:0 16px">
<h2>模拟收银台</h2><p>订单 {order_id}<br>金额 {o['amount'] / 100:.2f} 元 · 状态 {o['status']}</p>
<p style="color:#888">开发用，不会产生真实扣款。</p>
<button id=b style="padding:10px 20px">确认支付</button><p id=m></p>
<script>b.onclick=async()=>{{const r=await fetch('/v1/pay/webhook/mock',{{method:'POST',headers:{{'Content-Type':'application/json'}},
body:JSON.stringify({{order_id:'{order_id}',sig:'{sig}'}})}});m.textContent=r.ok?'支付成功，可以关掉这个页面':'失败：'+await r.text()}}</script>"""


# ======================= 管理后台接口 =======================
class TopUp(BaseModel):
    email: str
    amount: int


@app.post("/v1/admin/topup")
def admin_topup(body: TopUp, _=Depends(require_admin)):
    with db() as c:
        u = c.execute("SELECT id FROM users WHERE email=?", (body.email.lower(),)).fetchone()
        if not u:
            raise HTTPException(404, "no such user")
        book(c, u["id"], body.amount, "admin topup")
        bal = c.execute("SELECT balance FROM users WHERE id=?", (u["id"],)).fetchone()[0]
    return {"balance": bal}


@app.get("/v1/admin/users")
def admin_users(_=Depends(require_admin)):
    with db() as c:
        rows = c.execute("SELECT id,email,role,balance,disabled,created FROM users ORDER BY id").fetchall()
    return {"users": [dict(r) for r in rows]}


class UserPatch(BaseModel):
    role: str | None = None
    disabled: bool | None = None


@app.patch("/v1/admin/users/{user_id}")
def admin_user_patch(user_id: int, body: UserPatch, _=Depends(require_admin)):
    with db() as c:
        if body.role in ("admin", "user"):
            c.execute("UPDATE users SET role=? WHERE id=?", (body.role, user_id))
        if body.disabled is not None:
            c.execute("UPDATE users SET disabled=? WHERE id=?", (int(body.disabled), user_id))
    return {"ok": True}


class ChannelIn(BaseModel):
    name: str
    upstream: str
    api_key: str = ""
    base_url: str = ""
    models: str = "*"
    weight: int = 1
    priority: int = 0
    enabled: bool = True


def _mask(ch) -> dict:
    d = dict(ch)
    k = d.pop("api_key")
    d["api_key_hint"] = (k[:4] + "…" + k[-4:]) if len(k) > 10 else "…"
    return d


@app.get("/v1/admin/channels")
def admin_channels(_=Depends(require_admin)):
    with db() as c:
        return {"channels": [_mask(r) for r in c.execute("SELECT * FROM channels ORDER BY upstream, priority DESC, id")]}


@app.post("/v1/admin/channels")
def admin_channel_create(body: ChannelIn, _=Depends(require_admin)):
    if body.upstream not in DEFAULT_BASES or not body.api_key:
        raise HTTPException(400, "upstream 只能是 ark 或 dashscope，且要填 api_key")
    with db() as c:
        cid = c.execute("INSERT INTO channels(name,upstream,base_url,api_key,models,weight,priority,enabled,created) "
                        "VALUES(?,?,?,?,?,?,?,?,?)",
                        (body.name, body.upstream, body.base_url or DEFAULT_BASES[body.upstream], body.api_key,
                         body.models or "*", max(1, body.weight), body.priority, int(body.enabled),
                         time.time())).lastrowid
    return {"id": cid}


@app.patch("/v1/admin/channels/{cid}")
def admin_channel_patch(cid: int, body: dict, _=Depends(require_admin)):
    allowed = {"name", "base_url", "api_key", "models", "weight", "priority", "enabled"}
    sets = {k: v for k, v in body.items() if k in allowed and v not in (None, "")}
    if "enabled" in body:
        sets["enabled"] = int(bool(body["enabled"]))
    if sets.get("enabled") == 1:
        sets["cooldown_until"], sets["fail_count"] = 0, 0
    if not sets:
        raise HTTPException(400, "nothing to update")
    with db() as c:
        if not c.execute(f"UPDATE channels SET {', '.join(k + '=?' for k in sets)} WHERE id=?",
                         (*sets.values(), cid)).rowcount:
            raise HTTPException(404, "no such channel")
    return {"ok": True}


@app.delete("/v1/admin/channels/{cid}")
def admin_channel_delete(cid: int, _=Depends(require_admin)):
    with db() as c:
        c.execute("DELETE FROM channels WHERE id=?", (cid,))
    return {"ok": True}


@app.post("/v1/admin/channels/{cid}/test")
async def admin_channel_test(cid: int, _=Depends(require_admin)):
    ch = channels.get_channel(cid)
    if not ch:
        raise HTTPException(404, "no such channel")
    return await channels.probe(ch)


@app.get("/v1/admin/models")
def admin_models(_=Depends(require_admin)):
    with db() as c:
        rows = c.execute("SELECT * FROM models ORDER BY kind, id").fetchall()
    return {"models": [{**dict(r), "pricing": json.loads(r["pricing"])} for r in rows]}


class ModelIn(BaseModel):
    upstream: str
    kind: str
    pricing: dict
    enabled: bool = True
    note: str | None = None


@app.put("/v1/admin/models/{model_id}")
def admin_model_put(model_id: str, body: ModelIn, _=Depends(require_admin)):
    if body.upstream not in DEFAULT_BASES or body.kind not in ("image", "video"):
        raise HTTPException(400, "upstream 只能是 ark/dashscope，kind 只能是 image/video")
    p = body.pricing
    if body.kind == "image" and not isinstance(p.get("base"), (int, float)):
        raise HTTPException(400, "图片模型的 pricing 需要 base（分/张）")
    if body.kind == "video" and not isinstance(p.get("rates"), dict):
        raise HTTPException(400, "视频模型的 pricing 需要 rates（分辨率 → 分/秒）")
    with db() as c:
        c.execute("INSERT INTO models(id,upstream,kind,pricing,enabled,note) VALUES(?,?,?,?,?,?) "
                  "ON CONFLICT(id) DO UPDATE SET upstream=excluded.upstream, kind=excluded.kind, "
                  "pricing=excluded.pricing, enabled=excluded.enabled, note=excluded.note",
                  (model_id, body.upstream, body.kind, json.dumps(p), int(body.enabled), body.note))
    return {"ok": True}


@app.delete("/v1/admin/models/{model_id}")
def admin_model_delete(model_id: str, _=Depends(require_admin)):
    with db() as c:
        c.execute("DELETE FROM models WHERE id=?", (model_id,))
    return {"ok": True}


@app.get("/v1/admin/stats")
def admin_stats(days: int = 7, _=Depends(require_admin)):
    since = time.time() - days * 86400
    with db() as c:
        per_model = c.execute(
            "SELECT model, -SUM(delta) AS net, SUM(CASE WHEN delta<0 THEN 1 ELSE 0 END) AS calls "
            "FROM ledger WHERE ts>=? AND model IS NOT NULL GROUP BY model ORDER BY net DESC", (since,)).fetchall()
        paid = c.execute("SELECT COALESCE(SUM(amount),0) FROM orders WHERE status='paid' AND paid>=?",
                         (since,)).fetchone()[0]
        users = c.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    return {"days": days, "users": users, "paid_orders": paid,
            "revenue": sum(r["net"] or 0 for r in per_model), "per_model": [dict(r) for r in per_model]}


# ======================= 网页 =======================
@app.get("/")
def index():
    return RedirectResponse("/console")


@app.get("/console")
def console():
    return FileResponse(ROOT / "console.html")


# ======================= 本地测试模式（RELAY_LOCAL_TEST=1 且仅本机） =======================
def local_only(request: Request):
    if not LOCAL_TEST or (request.client and request.client.host) not in ("127.0.0.1", "::1", "localhost"):
        raise HTTPException(404, "not found")


class UpstreamKeys(BaseModel):
    ark_key: str = ""
    dashscope_key: str = ""


@app.get("/test", dependencies=[Depends(local_only)])
def test_page():
    return FileResponse(ROOT / "test.html")


@app.get("/v1/local/status", dependencies=[Depends(local_only)])
def local_status():
    with db() as c:
        ups = {r["upstream"] for r in c.execute("SELECT upstream FROM channels WHERE enabled=1")}
    return {u: u in ups for u in DEFAULT_BASES}


@app.post("/v1/local/upstream", dependencies=[Depends(local_only)])
def local_set_upstream(body: UpstreamKeys):
    """把测试页填的密钥存成名为 local-test-<上游> 的渠道。存在本机 relay-test.db 里，下次启动时自动删除。"""
    for up, key in (("ark", body.ark_key.strip()), ("dashscope", body.dashscope_key.strip())):
        if not key:
            continue
        with db() as c:
            if not c.execute("UPDATE channels SET api_key=?, enabled=1, cooldown_until=0, fail_count=0 "
                             "WHERE name=?", (key, f"local-test-{up}")).rowcount:
                c.execute("INSERT INTO channels(name,upstream,base_url,api_key,created) VALUES(?,?,?,?,?)",
                          (f"local-test-{up}", up, os.environ.get(f"UPSTREAM_{up.upper()}_BASE", DEFAULT_BASES[up]),
                           key, time.time()))
    return local_status()


@app.post("/v1/local/test-account", dependencies=[Depends(local_only)])
def local_test_account():
    with db() as c:
        u = c.execute("SELECT id, balance FROM users WHERE email=?", (TEST_EMAIL,)).fetchone()
        uid = u["id"] if u else c.execute("INSERT INTO users(email,role,balance,created) VALUES(?,'user',0,?)",
                                          (TEST_EMAIL, time.time())).lastrowid
        bal = u["balance"] if u else 0
        if bal < 10000:
            book(c, uid, 10000 - bal, "local test credit")
        _, key = _new_key(c, uid, "local test page")
    return {"api_key": key, "balance": 10000}


class SaveReq(BaseModel):
    urls: list[str]
    stem: str = "result"


@app.post("/v1/local/save", dependencies=[Depends(local_only)])
async def local_save(body: SaveReq):
    out = ROOT / "outputs"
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
