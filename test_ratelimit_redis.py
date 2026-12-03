"""Redis 限流单元测试：两个中转站实例共用一个 Redis 时计数共享。需要 pip install fakeredis redis。"""
import fakeredis
import redis

srv = fakeredis.FakeServer()
redis.Redis.from_url = staticmethod(lambda url: fakeredis.FakeRedis(server=srv))
from relay.ratelimit import RedisLimiter  # noqa: E402

a, b = RedisLimiter("redis://x"), RedisLimiter("redis://x")
res = [(a if i % 2 else b).hit(7, 5) for i in range(7)]
assert res == [True] * 5 + [False] * 2, res
print("PASS Redis 限流在多个实例间共享计数")
