"""端到端冒烟测试。先启动：
  uvicorn mock_upstream:app --port 9100
  UPSTREAM_ARK_BASE=http://127.0.0.1:9100/ark UPSTREAM_DASHSCOPE_BASE=http://127.0.0.1:9100/ds ADMIN_TOKEN=adm uvicorn app:app --port 8000
"""
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import httpx

B = os.environ.get("RELAY", "http://127.0.0.1:8000")
ARK, DS = f"{B}/ark/api/v3", f"{B}/dashscope/api/v1"
ok = True


def check(name, cond):
    global ok
    print(("PASS " if cond else "FAIL ") + name)
    ok &= bool(cond)


def bal(h):
    return httpx.get(f"{B}/v1/me", headers=h).json()["balance"]


def topup(email, amount):
    httpx.post(f"{B}/v1/admin/topup", headers={"x-admin-token": "adm"}, json={"email": email, "amount": amount})


# ---- 账户与密钥 ----
r = httpx.post(f"{B}/v1/register", json={"email": "demo@example.com"}).json()
H = {"Authorization": f"Bearer {r['api_key']}"}
check("注册拿到密钥和赠送额度", r["api_key"].startswith("sk-") and r["balance"] == 100)
check("重复注册 409", httpx.post(f"{B}/v1/register", json={"email": "demo@example.com"}).status_code == 409)
check("无密钥 401", httpx.get(f"{B}/v1/me").status_code == 401)
k2 = httpx.post(f"{B}/v1/keys", headers=H, json={"description": "laptop"}).json()
H2 = {"Authorization": f"Bearer {k2['api_key']}"}
check("新建第二把密钥可用", httpx.get(f"{B}/v1/me", headers=H2).status_code == 200)
httpx.delete(f"{B}/v1/keys/{k2['key_id']}", headers=H)
check("吊销后密钥失效", httpx.get(f"{B}/v1/me", headers=H2).status_code == 401)
check("列表里看得到两把，一把已吊销", [k["revoked"] for k in httpx.get(f"{B}/v1/keys", headers=H).json()["keys"]] == [0, 1])
topup("demo@example.com", 2000)
check("管理员充值", bal(H) == 2100)

# ---- 火山方舟格式：图片 ----
img = httpx.post(f"{ARK}/images/generations", headers=H,
                 json={"model": "doubao-seedream-5-0-260128", "prompt": "a cat", "n": 2}).json()
check("Seedream 出 2 张图，扣 2×15", len(img["data"]) == 2 and bal(H) == 2070)
httpx.post(f"{ARK}/images/generations", headers=H, json={"model": "doubao-seedream-5-0-260128", "prompt": "only-one", "n": 3})
check("只出 1 张时只收 1 张的钱", bal(H) == 2055)
bad = httpx.post(f"{ARK}/images/generations", headers=H, json={"model": "doubao-seedream-5-0-260128", "prompt": "refuse"})
check("上游拒绝 400 原样返回并退款", bad.status_code == 400 and bal(H) == 2055)
check("没上架的模型 404", httpx.post(f"{ARK}/images/generations", headers=H, json={"model": "x", "prompt": "a"}).status_code == 404)

# ---- 火山方舟格式：视频任务 ----
t = httpx.post(f"{ARK}/contents/generations/tasks", headers=H,
               json={"model": "doubao-seedance-2-0", "content": [{"type": "text", "text": "a dog"}]}).json()["id"]
check("Seedance 建任务预扣 300", bal(H) == 1755)
st = [httpx.get(f"{ARK}/contents/generations/tasks/{t}", headers=H).json()["status"] for _ in range(3)]
check("轮询到 succeeded，重复查询不重复结算", st[-2:] == ["succeeded", "succeeded"] and bal(H) == 1755)
tf = httpx.post(f"{ARK}/contents/generations/tasks", headers=H,
                json={"model": "doubao-seedance-2-0", "content": [{"type": "text", "text": "fail"}]}).json()["id"]
for _ in range(3):
    httpx.get(f"{ARK}/contents/generations/tasks/{tf}", headers=H)
check("上游任务失败自动退款（只退一次）", bal(H) == 1755)
tc = httpx.post(f"{ARK}/contents/generations/tasks", headers=H,
                json={"model": "doubao-seedance-2-0", "content": [{"type": "text", "text": "x"}]}).json()["id"]
httpx.delete(f"{ARK}/contents/generations/tasks/{tc}", headers=H)
httpx.get(f"{ARK}/contents/generations/tasks/{tc}", headers=H)
check("取消退款且不重复退", bal(H) == 1755)

# ---- 阿里百炼格式 ----
ds_body = {"model": "qwen-image-3.0-pro", "input": {"messages": [{"role": "user", "content": [{"text": "a fox"}]}]}}
d = httpx.post(f"{DS}/services/aigc/multimodal-generation/generation", headers=H, json=ds_body).json()
check("Qwen-Image 同步出图扣 25", d["output"]["choices"] and bal(H) == 1730)
ref = json.loads(json.dumps(ds_body)); ref["input"]["messages"][0]["content"][0]["text"] = "refuse"
httpx.post(f"{DS}/services/aigc/multimodal-generation/generation", headers=H, json=ref)
check("百炼 200+空结果（被拒）也退款", bal(H) == 1730)
a = httpx.post(f"{DS}/services/aigc/multimodal-generation/generation", headers={**H, "X-DashScope-Async": "enable"},
               json=ds_body).json()["output"]["task_id"]
s = [httpx.get(f"{DS}/tasks/{a}", headers=H).json()["output"]["task_status"] for _ in range(2)]
check("百炼异步任务轮询到 SUCCEEDED", s[-1] == "SUCCEEDED" and bal(H) == 1705)

# ---- 隔离、余额、限流 ----
o = httpx.post(f"{B}/v1/register", json={"email": "other@example.com"}).json()
HO = {"Authorization": f"Bearer {o['api_key']}"}
check("别人查不到我的任务", httpx.get(f"{ARK}/contents/generations/tasks/{t}", headers=HO).status_code == 404)
check("余额不足 402", httpx.post(f"{ARK}/contents/generations/tasks", headers=HO,
      json={"model": "doubao-seedance-2-0", "content": [{"type": "text", "text": "x"}]}).status_code == 402)

# ---- 命令行 ----
with tempfile.TemporaryDirectory() as home:
    env = {**os.environ, "HOME": home, "USERPROFILE": home, "RELAY_POLL_S": "0.1"}
    cli = [sys.executable, str(Path(__file__).with_name("relay_cli.py"))]

    def run(*args):
        return subprocess.run(cli + list(args), env=env, capture_output=True, text=True, cwd=home)

    run("setup", "--api-key", r["api_key"], "--base-url", B)
    check("CLI balance", "17.05" in run("balance").stdout)
    check("CLI models", "doubao-seedance-2-0" in run("models").stdout)
    out = run("--json", "run", "doubao-seedream-5-0-260128", "--prompt", "a cat", "--n", "2")
    files = json.loads(out.stdout)["downloaded_files"]
    check("CLI 生图并下载 2 个 png 到本地", len(files) == 2 and all(Path(f).read_bytes()[:4] == b"\x89PNG" for f in files))
    out = run("--json", "run", "doubao-seedance-2-0", "--prompt", "a dog")
    v = json.loads(out.stdout)["downloaded_files"]
    check("CLI 生视频：轮询 + 下载 mp4", len(v) == 1 and v[0].endswith(".mp4"))
    tid = json.loads(run("--json", "run", "qwen-image-3.0-pro", "--prompt", "x", "--async").stdout)["task_id"]
    check("CLI --async 再 status 取回", len(json.loads(run("--json", "status", tid).stdout)["downloaded_files"]) == 1)

codes = [httpx.post(f"{ARK}/images/generations", headers=H, json={"model": "doubao-seedream-5-0-260128",
         "prompt": "x"}).status_code for _ in range(25)]
check("限流 429 生效", 429 in codes)

# ======================= v0.3 新功能 =======================
M = os.environ.get("MOCK", "http://127.0.0.1:9100")


def new_user(email, credit=5000):
    r = httpx.post(f"{B}/v1/register", json={"email": email}).json()
    topup(email, credit)
    return {"Authorization": f"Bearer {r['api_key']}"}


# ---- 账户：密码登录、管理员权限 ----
rp = httpx.post(f"{B}/v1/register", json={"email": "pw@example.com", "password": "secret-123"}).json()
check("第一个用户自动是管理员，后面的是普通用户", r["role"] == "admin" and rp["role"] == "user")
check("密码注册直接拿到登录会话", httpx.get(f"{B}/v1/me", headers={"Authorization": f"Bearer {rp['session']}"}).status_code == 200)
check("密码错误 401", httpx.post(f"{B}/v1/login", json={"email": "pw@example.com", "password": "wrong-pass"}).status_code == 401)
sess = httpx.post(f"{B}/v1/login", json={"email": "pw@example.com", "password": "secret-123"}).json()["session"]
HS = {"Authorization": f"Bearer {sess}"}
check("普通用户进不了管理接口", httpx.get(f"{B}/v1/admin/channels", headers=HS).status_code == 403)
check("管理员能看渠道列表，密钥被打码", all("api_key" not in c for c in
      httpx.get(f"{B}/v1/admin/channels", headers=H).json()["channels"]))

# ---- OpenAI 兼容：图片 + 按分辨率计价 ----
U1 = new_user("oai@example.com")  # 100 + 5000 = 5100
o = httpx.post(f"{B}/v1/images/generations", headers=U1,
               json={"model": "doubao-seedream-5-0-260128", "prompt": "a cat", "size": "4K", "n": 2}).json()
check("OpenAI 生图（方舟）返回 data[].url，4K 两张按 2×15×2 计费",
      len(o["data"]) == 2 and o["data"][0]["url"].startswith("http") and bal(U1) == 5040)
o = httpx.post(f"{B}/v1/images/generations", headers=U1,
               json={"model": "qwen-image-3.0-pro", "prompt": "a fox", "size": "2048x2048"}).json()
check("OpenAI 生图（百炼）2048x2048 归为 2K 档，25×1.5 计费", len(o["data"]) == 1 and bal(U1) == 5002)
e = httpx.post(f"{B}/v1/images/generations", headers=U1, json={"model": "doubao-seedream-5-0-260128", "prompt": "refuse"})
check("OpenAI 生图被拒：返回错误并退款", e.status_code == 400 and bal(U1) == 5002)

# ---- OpenAI 兼容：视频（按秒×分辨率） ----
v = httpx.post(f"{B}/v1/videos", headers=U1,
               json={"model": "doubao-seedance-2-0", "prompt": "a dog", "seconds": 10, "size": "1920x1080"}).json()
check("建视频任务：1080p×10 秒按 120×10 预扣", v["status"] == "queued" and v["cost"] == 1200 and bal(U1) == 3802)
check("时长和分辨率按方舟参数写进了提示词",
      httpx.get(f"{M}/_prompt/{v['id']}").json()["prompt"] == "a dog --resolution 1080p --duration 10")
st = [httpx.get(f"{B}/v1/videos/{v['id']}", headers=U1).json() for _ in range(2)]
check("查视频：in_progress → completed，带 video_url", st[0]["status"] == "in_progress"
      and st[1]["status"] == "completed" and st[1]["video_url"].endswith(".mp4"))
c = httpx.get(f"{B}/v1/videos/{v['id']}/content", headers=U1, follow_redirects=False)
check("取视频文件：302 跳到上游地址", c.status_code == 302 and c.headers["location"].endswith(".mp4"))
check("超过最大时长 400 且不扣费", httpx.post(f"{B}/v1/videos", headers=U1, json={"model": "doubao-seedance-2-0",
      "prompt": "x", "seconds": 30}).status_code == 400 and bal(U1) == 3802)
vf = httpx.post(f"{B}/v1/videos", headers=U1, json={"model": "doubao-seedance-2-0", "prompt": "fail"}).json()
for _ in range(2):
    sf = httpx.get(f"{B}/v1/videos/{vf['id']}", headers=U1).json()
check("视频失败 → failed 并退款", sf["status"] == "failed" and bal(U1) == 3802)

# ---- 渠道：失败自动切换 ----
A = {"x-admin-token": "adm"}
bad = httpx.post(f"{B}/v1/admin/channels", headers=A, json={"name": "bad", "upstream": "ark", "api_key": "bad",
      "base_url": f"{M}/ark", "priority": 10}).json()["id"]
flaky = httpx.post(f"{B}/v1/admin/channels", headers=A, json={"name": "flaky", "upstream": "ark", "api_key": "flaky",
        "base_url": f"{M}/ark", "priority": 5}).json()["id"]
U2 = new_user("lb@example.com")
n0 = len(httpx.get(f"{M}/_seen").json()["keys"])
o = httpx.post(f"{B}/v1/images/generations", headers=U2, json={"model": "doubao-seedream-5-0-260128", "prompt": "x"})
seen = httpx.get(f"{M}/_seen").json()["keys"][n0:]
check("高优先级渠道 401、次级 500，自动切到能用的渠道并成功", o.status_code == 200 and seen == ["bad", "flaky", "t"])
chs = {c["id"]: c for c in httpx.get(f"{B}/v1/admin/channels", headers=A).json()["channels"]}
check("出错的渠道进入冷却并记录错误", chs[bad]["fail_count"] == 1 and chs[bad]["cooldown_until"] > 0
      and "401" in chs[bad]["last_error"])
n0 = len(httpx.get(f"{M}/_seen").json()["keys"])
httpx.post(f"{B}/v1/images/generations", headers=U2, json={"model": "doubao-seedream-5-0-260128", "prompt": "x"})
check("冷却中的渠道被跳过", httpx.get(f"{M}/_seen").json()["keys"][n0:] == ["t"])
check("测试渠道：失效密钥被识别", httpx.post(f"{B}/v1/admin/channels/{bad}/test", headers=A).json()["ok"] is False)
for cid in (bad, flaky):
    httpx.delete(f"{B}/v1/admin/channels/{cid}", headers=A)

# ---- 渠道：负载均衡 + 异步任务回原渠道查询 ----
for name, w in (("lb-a", 1), ("lb-b", 3)):
    httpx.post(f"{B}/v1/admin/channels", headers=A, json={"name": name, "upstream": "ark", "api_key": name,
               "base_url": f"{M}/ark", "priority": 20, "weight": w})
U3 = new_user("lb2@example.com")
n0 = len(httpx.get(f"{M}/_seen").json()["keys"])
for _ in range(16):
    httpx.post(f"{B}/v1/images/generations", headers=U3, json={"model": "doubao-seedream-5-0-260128", "prompt": "x"})
used = httpx.get(f"{M}/_seen").json()["keys"][n0:]
check(f"同优先级按权重分流（a={used.count('lb-a')} b={used.count('lb-b')}）",
      used.count("lb-a") >= 1 and used.count("lb-b") > used.count("lb-a") and set(used) == {"lb-a", "lb-b"})
U4 = new_user("lb3@example.com")
vid = httpx.post(f"{B}/v1/videos", headers=U4, json={"model": "doubao-seedance-2-0", "prompt": "x"}).json()["id"]
k_create = httpx.get(f"{M}/_seen").json()["keys"][-1]
httpx.get(f"{B}/v1/videos/{vid}", headers=U4)
check("异步任务用建任务时的同一个渠道查询", httpx.get(f"{M}/_seen").json()["keys"][-1] == k_create)

# ---- 管理：改价格立即生效 ----
httpx.put(f"{B}/v1/admin/models/doubao-seedream-5-0-260128", headers=H, json={"upstream": "ark", "kind": "image",
          "pricing": {"per": "image", "base": 50, "default_tier": "2K", "tiers": {"1K": 1, "2K": 1, "4K": 2}}})
U5 = new_user("price@example.com")
httpx.post(f"{B}/v1/images/generations", headers=U5, json={"model": "doubao-seedream-5-0-260128", "prompt": "x"})
check("管理员改价后按新价格扣费", bal(U5) == 5050)
check("模型列表显示新价格", any(m["id"] == "doubao-seedream-5-0-260128" and m["price_text"].startswith("0.50")
      for m in httpx.get(f"{B}/v1/models").json()["models"]))

# ---- 支付（模拟） ----
od = httpx.post(f"{B}/v1/pay/orders", headers=U5, json={"amount": 1000, "provider": "mock"}).json()
sig = od["pay_url"].split("sig=")[1]
check("伪造签名的回调被拒", httpx.post(f"{B}/v1/pay/webhook/mock", json={"order_id": od["order_id"], "sig": "x"}).status_code == 400)
httpx.post(f"{B}/v1/pay/webhook/mock", json={"order_id": od["order_id"], "sig": sig})
httpx.post(f"{B}/v1/pay/webhook/mock", json={"order_id": od["order_id"], "sig": sig})
check("支付回调到账，重复回调不重复加钱", bal(U5) == 6050)
check("模拟收银台页面能打开", httpx.get(od["pay_url"]).status_code == 200)

sys.exit(0 if ok else 1)
