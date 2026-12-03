"""模拟火山方舟和阿里百炼，没有真实密钥时本地测试用。  uvicorn mock_upstream:app --port 9100
配合：UPSTREAM_ARK_BASE=http://127.0.0.1:9100/ark  UPSTREAM_DASHSCOPE_BASE=http://127.0.0.1:9100/ds"""
import uuid

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response

app = FastAPI()
BASE = "http://127.0.0.1:9100"
tasks: dict[str, dict] = {}
PNG = bytes.fromhex("89504e470d0a1a0a0000000d4948445200000001000000010806000000"
                    "1f15c4890000000d49444154789c6360000002000154a24f5d0000000049454e44ae426082")


@app.get("/files/{name}")
def file(name: str):
    return Response(PNG if name.endswith(".png") else b"fake-mp4-bytes",
                    media_type="image/png" if name.endswith(".png") else "video/mp4")


# ----- 火山方舟 -----
@app.post("/ark/images/generations")
async def ark_image(req: Request):
    b = await req.json()
    if "refuse" in b.get("prompt", ""):
        return JSONResponse({"error": {"code": "InputTextSensitiveContentDetected", "message": "refused"}}, 400)
    n = int(b.get("n") or 1)
    got = 1 if "only-one" in b["prompt"] else n
    return {"model": b["model"], "data": [{"url": f"{BASE}/files/{uuid.uuid4().hex}.png"} for _ in range(got)],
            "usage": {"generated_images": got}}


@app.post("/ark/contents/generations/tasks")
async def ark_task_create(req: Request):
    b = await req.json()
    tid = "cgt-" + uuid.uuid4().hex[:12]
    prompt = b["content"][0]["text"]
    tasks[tid] = {"polls": 0, "fail": "fail" in prompt}
    return {"id": tid}


@app.get("/ark/contents/generations/tasks/{tid}")
def ark_task_get(tid: str):
    t = tasks[tid]
    t["polls"] += 1
    if t.get("cancelled"):
        return {"id": tid, "status": "cancelled"}
    if t["polls"] < 2:
        return {"id": tid, "status": "running"}
    if t["fail"]:
        return {"id": tid, "status": "failed", "error": {"message": "mock failure"}}
    return {"id": tid, "status": "succeeded", "content": {"video_url": f"{BASE}/files/{tid}.mp4"},
            "usage": {"completion_tokens": 1000}}


@app.delete("/ark/contents/generations/tasks/{tid}")
def ark_task_cancel(tid: str):
    tasks[tid]["cancelled"] = True
    return {}


# ----- 阿里百炼 -----
def _ds_done(n: int) -> dict:
    return {"output": {"task_status": "SUCCEEDED", "choices": [
        {"message": {"content": [{"image": f"{BASE}/files/{uuid.uuid4().hex}.png"}]}} for _ in range(n)]},
        "usage": {"image_count": n}, "request_id": uuid.uuid4().hex}


@app.post("/ds/services/aigc/multimodal-generation/generation")
async def ds_gen(req: Request):
    b = await req.json()
    n = int((b.get("parameters") or {}).get("n") or 1)
    text = b["input"]["messages"][0]["content"][-1]["text"]
    if req.headers.get("x-dashscope-async") == "enable":
        tid = uuid.uuid4().hex
        tasks[tid] = {"polls": 0, "n": n}
        return {"output": {"task_id": tid, "task_status": "PENDING"}}
    if "refuse" in text:
        return {"output": {"choices": []}, "code": "DataInspectionFailed"}  # 百炼被拒时就是 200 + 空结果
    return _ds_done(n)


@app.get("/ds/tasks/{tid}")
def ds_task(tid: str):
    t = tasks[tid]
    t["polls"] += 1
    return {"output": {"task_status": "RUNNING"}} if t["polls"] < 2 else _ds_done(t["n"])
