"""relay —— 中转站命令行，照 fal 的 genmedia CLI 设计：

  relay setup --api-key sk-... [--base-url https://中转站]     保存到 ~/.relay/config.json
  relay models                                                 看能用的模型和价格
  relay run <模型> --prompt "..." [--size 2K] [--n 2] [--image 参考图.png] [--seconds 5 --resolution 720p] [--out 目录] [--async]
                                                               生成并下载到本地（默认 ./outputs）
  relay status <task_id> [--out 目录]                           查异步任务，完成就下载
  relay cancel <task_id>
  relay balance
  relay keys create [--desc 说明] | list | revoke <key_id>

生成好的文件直接从上游 CDN 下载到本机，不经过中转站，也不上传到任何网页端。
加 --json 输出机器可读的结果（含 downloaded_files），方便 御 或脚本调用。
"""
import argparse
import base64
import json
import mimetypes
import os
import sys
import time
from pathlib import Path

import httpx

CONF = Path.home() / ".relay" / "config.json"


def load_conf() -> dict:
    conf = json.loads(CONF.read_text(encoding="utf-8")) if CONF.exists() else {}
    conf["api_key"] = os.environ.get("RELAY_API_KEY") or conf.get("api_key", "")
    conf["base_url"] = (os.environ.get("RELAY_BASE_URL") or conf.get("base_url") or "http://127.0.0.1:8000").rstrip("/")
    if not conf["api_key"]:
        sys.exit("还没登录：先运行 relay setup --api-key sk-...")
    return conf


class Relay:
    def __init__(self, conf: dict):
        self.base = conf["base_url"]
        self.http = httpx.Client(timeout=httpx.Timeout(300, connect=10),
                                 headers={"Authorization": f"Bearer {conf['api_key']}"})

    def call(self, method: str, path: str, **kw) -> dict:
        r = self.http.request(method, self.base + path, **kw)
        if r.status_code >= 400:
            sys.exit(f"错误 {r.status_code}: {r.text}")
        return r.json()

    def model(self, model_id: str) -> dict:
        for m in self.call("GET", "/v1/models")["models"]:
            if m["id"] == model_id:
                return m
        sys.exit(f"没有这个模型：{model_id}（relay models 查看可用模型）")


def data_url(path: str) -> str:
    mime = mimetypes.guess_type(path)[0] or "image/png"
    return f"data:{mime};base64," + base64.b64encode(Path(path).read_bytes()).decode()


def download(urls: list[str], out: Path, stem: str) -> list[str]:
    out.mkdir(parents=True, exist_ok=True)
    saved = []
    with httpx.Client(timeout=300, follow_redirects=True) as h:
        for i, url in enumerate(urls):
            r = h.get(url)
            r.raise_for_status()
            ext = mimetypes.guess_extension(r.headers.get("content-type", "").split(";")[0]) or Path(url.split("?")[0]).suffix or ".bin"
            p = out / f"{stem}_{i}{ext}"
            p.write_bytes(r.content)
            saved.append(str(p.resolve()))
    return saved


def poll(fetch, done, failed, interval: float, label: str) -> dict:
    t0 = time.time()
    while True:
        s = fetch()
        if done(s):
            return s
        if (err := failed(s)) is not None:
            sys.exit(f"任务失败（已退款）：{err}")
        print(f"\r{label} … {int(time.time() - t0)}s", end="", file=sys.stderr, flush=True)
        time.sleep(interval)


def ark_video_urls(s: dict) -> list[str]:
    return [u] if (u := (s.get("content") or {}).get("video_url")) else []


def ds_urls(s: dict) -> list[str]:
    return [b["image"] for ch in (s.get("output") or {}).get("choices") or []
            for b in (ch.get("message") or {}).get("content") or [] if b.get("image")]


def collect(rl: Relay, upstream: str, task_id: str) -> list[str]:
    if upstream == "ark":
        s = poll(lambda: rl.call("GET", f"/ark/api/v3/contents/generations/tasks/{task_id}"),
                 lambda s: s.get("status") == "succeeded",
                 lambda s: s.get("error") or s["status"] if s.get("status") in ("failed", "cancelled", "expired") else None,
                 float(os.environ.get("RELAY_POLL_S", 5)), "生成视频中")
        return ark_video_urls(s)
    s = poll(lambda: rl.call("GET", f"/dashscope/api/v1/tasks/{task_id}"),
             lambda s: (s.get("output") or {}).get("task_status", "").upper() == "SUCCEEDED",
             lambda s: s.get("message") or "failed"
             if (s.get("output") or {}).get("task_status", "").upper() in ("FAILED", "CANCELED", "UNKNOWN") else None,
             float(os.environ.get("RELAY_POLL_S", 2)), "生成图片中")
    return ds_urls(s)


def emit(args, payload: dict, human: str):
    print(json.dumps(payload, ensure_ascii=False) if args.json else human)


# ---------- 子命令 ----------
def cmd_setup(a):
    CONF.parent.mkdir(parents=True, exist_ok=True)
    CONF.write_text(json.dumps({"api_key": a.api_key, "base_url": a.base_url}, indent=2), encoding="utf-8")
    try:
        os.chmod(CONF, 0o600)
    except OSError:
        pass
    print(f"已保存到 {CONF}")


def cmd_models(a):
    ms = Relay(load_conf()).call("GET", "/v1/models")
    if a.json:
        return print(json.dumps(ms, ensure_ascii=False))
    for m in ms["models"]:
        print(f"{m['kind']:5}  {m['id']:34}  {m['price_text']}")


def cmd_run(a):
    rl = Relay(load_conf())
    m = rl.model(a.model)
    refs = [data_url(p) for p in a.image]
    out = Path(a.out)
    if m["upstream"] == "ark" and m["kind"] == "image":
        body = {"model": a.model, "prompt": a.prompt, "n": a.n, **({"size": a.size} if a.size else {})}
        if refs:
            body["image"] = refs[0] if len(refs) == 1 else refs
        r = rl.call("POST", "/ark/api/v3/images/generations", json=body)
        urls, rid = [d["url"] for d in r.get("data", []) if d.get("url")], f"img{int(time.time())}"
    elif m["upstream"] == "ark":
        text = a.prompt + (f" --duration {a.seconds}" if a.seconds else "") + (f" --resolution {a.resolution}" if a.resolution else "")
        content = [{"type": "text", "text": text}] + [{"type": "image_url", "image_url": {"url": u}} for u in refs]
        rid = rl.call("POST", "/ark/api/v3/contents/generations/tasks", json={"model": a.model, "content": content})["id"]
        if a.async_:
            return emit(a, {"task_id": rid}, f"已提交，任务号 {rid}\n之后运行：relay status {rid}")
        urls = collect(rl, "ark", rid)
    else:
        params = {k: v for k, v in (("size", a.size), ("n", a.n if a.n > 1 else None)) if v}
        body = {"model": a.model, "input": {"messages": [{"role": "user", "content":
                [{"image": u} for u in refs] + [{"text": a.prompt}]}]}, **({"parameters": params} if params else {})}
        hdr = {"X-DashScope-Async": "enable"} if a.async_ else {}
        r = rl.call("POST", "/dashscope/api/v1/services/aigc/multimodal-generation/generation", json=body, headers=hdr)
        if a.async_:
            rid = r["output"]["task_id"]
            return emit(a, {"task_id": rid}, f"已提交，任务号 {rid}\n之后运行：relay status {rid}")
        urls, rid = ds_urls(r), r.get("request_id") or f"img{int(time.time())}"
    if not urls:
        sys.exit("上游没有返回结果（可能是提示词被拒，费用已退回）")
    saved = download(urls, out, f"{a.model}_{rid}")
    emit(a, {"task_id": rid, "downloaded_files": saved}, "\n已保存：\n" + "\n".join(saved))


def cmd_status(a):
    rl = Relay(load_conf())
    job = rl.call("GET", f"/v1/jobs/{a.task_id}")
    saved = download(collect(rl, job["upstream"], a.task_id), Path(a.out), f"{job['model']}_{a.task_id}")
    emit(a, {"task_id": a.task_id, "downloaded_files": saved}, "\n已保存：\n" + "\n".join(saved))


def cmd_cancel(a):
    rl = Relay(load_conf())
    job = rl.call("GET", f"/v1/jobs/{a.task_id}")
    if job["upstream"] != "ark":
        sys.exit("百炼的任务不支持取消")
    rl.call("DELETE", f"/ark/api/v3/contents/generations/tasks/{a.task_id}")
    print("已取消，费用已退回")


def cmd_balance(a):
    me = Relay(load_conf()).call("GET", "/v1/me")
    emit(a, me, f"{me['email']}  余额 {me['balance'] / 100:.2f} 元")


def cmd_keys(a):
    rl = Relay(load_conf())
    if a.action == "create":
        k = rl.call("POST", "/v1/keys", json={"description": a.desc})
        emit(a, k, f"新密钥（只显示这一次）：{k['api_key']}\nID：{k['key_id']}")
    elif a.action == "list":
        ks = rl.call("GET", "/v1/keys")["keys"]
        if a.json:
            return print(json.dumps(ks, ensure_ascii=False))
        for k in ks:
            print(f"{k['id']}  {k['hint']}  {'已吊销' if k['revoked'] else '有效'}  {k['description']}")
    else:
        if not a.key_id:
            sys.exit("用法：relay keys revoke <key_id>")
        rl.call("DELETE", f"/v1/keys/{a.key_id}")
        print(f"已吊销 {a.key_id}")


def main(argv=None):
    p = argparse.ArgumentParser(prog="relay", description="中转站命令行")
    p.add_argument("--json", action="store_true", help="输出 JSON")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("setup"); s.add_argument("--api-key", required=True); s.add_argument("--base-url", default="http://127.0.0.1:8000"); s.set_defaults(f=cmd_setup)
    sub.add_parser("models").set_defaults(f=cmd_models)
    r = sub.add_parser("run")
    r.add_argument("model"); r.add_argument("--prompt", required=True); r.add_argument("--size")
    r.add_argument("--n", type=int, default=1); r.add_argument("--image", action="append", default=[], help="参考图，可多次")
    r.add_argument("--seconds", type=int, help="视频时长（秒）"); r.add_argument("--resolution", help="视频分辨率，如 720p")
    r.add_argument("--out", default="outputs"); r.add_argument("--async", dest="async_", action="store_true")
    r.set_defaults(f=cmd_run)
    st = sub.add_parser("status"); st.add_argument("task_id"); st.add_argument("--out", default="outputs"); st.set_defaults(f=cmd_status)
    c = sub.add_parser("cancel"); c.add_argument("task_id"); c.set_defaults(f=cmd_cancel)
    sub.add_parser("balance").set_defaults(f=cmd_balance)
    k = sub.add_parser("keys"); k.add_argument("action", choices=["create", "list", "revoke"])
    k.add_argument("key_id", nargs="?"); k.add_argument("--desc", default=""); k.set_defaults(f=cmd_keys)
    a = p.parse_args(argv)
    a.f(a)


if __name__ == "__main__":
    main()
