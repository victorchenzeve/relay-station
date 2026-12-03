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

sys.exit(0 if ok else 1)
