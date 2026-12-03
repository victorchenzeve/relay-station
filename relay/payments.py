"""在线支付接口。真实支付商（支付宝 / 微信支付 / Stripe 等）还没定，先给出统一接口和一个“模拟支付”实现：
  create(order) -> {"pay_url": ...}         生成付款链接/二维码内容
  verify(request) -> (order_id, provider_ref) | None   校验支付商回调签名，返回已付款的订单
新接一家时实现一个 Provider 类并加进 PROVIDERS 即可。"""
import hashlib
import hmac
import os

PAY_SECRET = os.environ.get("PAY_MOCK_SECRET", "dev-mock-secret")


class MockProvider:
    """开发用：付款链接指向本站的模拟收银台，点“确认支付”即回调成功。生产环境请关掉（PAY_PROVIDERS 不含 mock）。"""

    name = "mock"

    def sign(self, order_id: str) -> str:
        return hmac.new(PAY_SECRET.encode(), order_id.encode(), hashlib.sha256).hexdigest()

    def create(self, order: dict, base_url: str) -> dict:
        return {"pay_url": f"{base_url}/pay/mock/{order['id']}?sig={self.sign(order['id'])}"}

    async def verify(self, request) -> tuple[str, str] | None:
        body = await request.json()
        oid, sig = body.get("order_id", ""), body.get("sig", "")
        if hmac.compare_digest(sig, self.sign(oid)):
            return oid, "mock-" + oid
        return None


ENABLED = [p.strip() for p in os.environ.get("PAY_PROVIDERS", "mock").split(",") if p.strip()]
PROVIDERS = {p.name: p for p in (MockProvider(),) if p.name in ENABLED}
