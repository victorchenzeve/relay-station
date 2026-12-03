# 用御(YU 0.6.6)原封不动的 ark.py / dashscope.py 打中转站，只改 base_url 和密钥
# 运行：PYTHONPATH 指向一个精简 yu 包（复制御的 interfaces/generator.py、types/usage.py、providers/generation/{helpers,ark,dashscope}.py，registry.py 换成空的 register_generator），先按 README 起好 mock 和中转站
import asyncio, httpx, sys
from yu.interfaces.generator import GenerationParams
from yu.providers.generation.ark import ArkGenerator
from yu.providers.generation.dashscope import DashScopeImageGenerator
from yu.providers.generation.helpers import materialize
import yu.providers.generation.ark as ark_mod
ark_mod._POLL_INTERVAL_S = 0.1
B = "http://127.0.0.1:8000"
key = httpx.post(f"{B}/v1/register", json={"email": "yu@example.com"}).json()["api_key"]
httpx.post(f"{B}/v1/admin/topup", headers={"x-admin-token": "adm"}, json={"email": "yu@example.com", "amount": 1000})
async def main():
    ark, ds = ArkGenerator(), DashScopeImageGenerator()
    r1 = await ark.generate(api_key=key, base_url=f"{B}/ark/api/v3", model="doubao-seedream-5-0-260128", params=GenerationParams(prompt="cat", n=2))
    r2 = await ark.generate(api_key=key, base_url=f"{B}/ark/api/v3", model="doubao-seedance-2-0", params=GenerationParams(prompt="dog"))
    r3 = await ds.generate(api_key=key, base_url=f"{B}/dashscope/api/v1", model="qwen-image-3.0-pro", params=GenerationParams(prompt="fox"))
    r4 = await ds.generate(api_key=key, base_url=f"{B}/dashscope/api/v1", model="qwen-image-3.0-pro", params=GenerationParams(prompt="fox"), asynchronous=True)
    arts = await materialize(r1.artifacts + r2.artifacts + r3.artifacts + r4.artifacts)
    print("YU 拿到产物:", [(a.mime, len(a.data)) for a in arts])
    bal = httpx.get(f"{B}/v1/me", headers={"Authorization": f"Bearer {key}"}).json()["balance"]
    print("余额", bal, "预期", 1100 - 30 - 300 - 25 - 25)
    sys.exit(0 if len(arts) == 5 and bal == 720 else 1)
asyncio.run(main())
