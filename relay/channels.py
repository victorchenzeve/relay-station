"""渠道：同一上游/模型可配多把上游密钥。按优先级分组，组内按权重随机（负载均衡）；
请求失败（网络错误、429、5xx、密钥失效 401/403）时冷却这个渠道并自动换下一个重试。"""
import logging
import random
import time

import httpx

from .db import db
from .upstreams import USE_PROXY

log = logging.getLogger("relay")
client = httpx.AsyncClient(timeout=httpx.Timeout(300, connect=10), trust_env=USE_PROXY)

RETRYABLE = {401, 403, 408, 409, 425, 429}


def _serves(ch, model: str | None) -> bool:
    if ch["models"].strip() in ("", "*") or model is None:
        return True
    return model in [m.strip() for m in ch["models"].split(",")]


def candidates(upstream: str, model: str | None) -> list:
    now = time.time()
    with db() as c:
        rows = [r for r in c.execute("SELECT * FROM channels WHERE upstream=? AND enabled=1", (upstream,))
                if _serves(r, model)]
    ready = [r for r in rows if (r["cooldown_until"] or 0) <= now]
    ready_ids = {r["id"] for r in ready}
    cooling = sorted((r for r in rows if r["id"] not in ready_ids), key=lambda r: r["cooldown_until"])
    ordered = []
    for prio in sorted({r["priority"] for r in ready}, reverse=True):
        group = [r for r in ready if r["priority"] == prio]
        # 按权重不放回随机排序：权重越大越靠前，越常被选中
        group.sort(key=lambda r: random.random() ** (1 / max(1, r["weight"])), reverse=True)
        ordered += group
    return ordered + cooling  # 全部在冷却时也兜底试一试


def _mark(ch_id: int, ok: bool, err: str = "", status: int = 0):
    with db() as c:
        if ok:
            c.execute("UPDATE channels SET fail_count=0, cooldown_until=0, used_count=used_count+1 WHERE id=?", (ch_id,))
        else:
            row = c.execute("SELECT fail_count FROM channels WHERE id=?", (ch_id,)).fetchone()
            fails = (row["fail_count"] if row else 0) + 1
            wait = 600 if status in (401, 403) else min(30 * fails, 600)
            c.execute("UPDATE channels SET fail_count=?, cooldown_until=?, last_error=? WHERE id=?",
                      (fails, time.time() + wait, err[:300], ch_id))


def get_channel(ch_id: int):
    with db() as c:
        return c.execute("SELECT * FROM channels WHERE id=?", (ch_id,)).fetchone()


async def send(ch, method: str, path: str, json_body=None, headers=None) -> httpx.Response:
    h = {"Authorization": f"Bearer {ch['api_key']}", "Content-Type": "application/json", **(headers or {})}
    t0 = time.time()
    r = await client.request(method, ch["base_url"].rstrip("/") + path, json=json_body, headers=h)
    log.info("channel %s(%s) %s %s -> %s in %.1fs", ch["id"], ch["name"], method, path, r.status_code, time.time() - t0)
    return r


async def call(upstream: str, model: str | None, method: str, path: str, *, json_body=None, headers=None,
               channel_id: int | None = None) -> tuple[httpx.Response, int | None]:
    """返回 (响应, 实际使用的渠道 id)。指定 channel_id 时只用这个渠道（查询异步任务必须回原渠道）。"""
    chans = [get_channel(channel_id)] if channel_id else candidates(upstream, model)
    chans = [c for c in chans if c is not None]
    if not chans:
        return httpx.Response(503, json={"error": {"message": f"{upstream} 没有可用渠道，请在管理后台添加"}}), None
    last: httpx.Response | None = None
    for ch in chans:
        try:
            r = await send(ch, method, path, json_body, headers)
        except httpx.HTTPError as e:
            log.warning("channel %s failed: %r", ch["id"], e)
            _mark(ch["id"], False, repr(e))
            last = httpx.Response(502, json={"error": {"message": f"upstream unreachable: {e}"}})
            continue
        if r.status_code >= 500 or r.status_code in RETRYABLE:
            log.warning("channel %s error %s: %s", ch["id"], r.status_code, r.text[:300])
            _mark(ch["id"], False, f"{r.status_code} {r.text[:200]}", r.status_code)
            last = r
            if channel_id:
                break
            continue
        _mark(ch["id"], True)
        return r, ch["id"]
    return last, None


async def probe(ch) -> dict:
    """管理后台“测试渠道”：用一个必然失败的轻请求看密钥是否被接受（不产生费用）。"""
    path = "/contents/generations/tasks/relay-probe" if ch["upstream"] == "ark" else "/tasks/relay-probe"
    try:
        r = await send(ch, "GET", path)
    except httpx.HTTPError as e:
        return {"ok": False, "detail": f"连不上：{e}"}
    ok = r.status_code not in (401, 403) and r.status_code < 500
    return {"ok": ok, "status": r.status_code,
            "detail": "密钥被接受" if ok else f"上游返回 {r.status_code}: {r.text[:200]}"}
