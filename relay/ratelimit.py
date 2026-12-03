"""限流：每个用户每分钟最多 RATE_PER_MIN 次生成请求。
默认存在本进程内存（单机够用）；设了 REDIS_URL 就存在 Redis 里，多个实例共享计数、重启也不丢。"""
import os
import threading
import time

from fastapi import HTTPException

RATE_PER_MIN = int(os.environ.get("RATE_PER_MIN", "20"))
REDIS_URL = os.environ.get("REDIS_URL", "")


class MemoryLimiter:
    def __init__(self):
        self.hits: dict[int, list[float]] = {}
        self.lock = threading.Lock()

    def hit(self, user_id: int, limit: int) -> bool:
        now = time.time()
        with self.lock:
            h = [t for t in self.hits.get(user_id, []) if now - t < 60]
            ok = len(h) < limit
            if ok:
                h.append(now)
            self.hits[user_id] = h
            return ok


class RedisLimiter:
    """固定窗口计数：key = relay:rl:<用户>:<当前分钟>，INCR 后设 70 秒过期。"""

    def __init__(self, url: str):
        import redis  # 只有配置了 REDIS_URL 才需要安装 redis 包

        self.r = redis.Redis.from_url(url)

    def hit(self, user_id: int, limit: int) -> bool:
        key = f"relay:rl:{user_id}:{int(time.time() // 60)}"
        pipe = self.r.pipeline()
        pipe.incr(key)
        pipe.expire(key, 70)
        count, _ = pipe.execute()
        return count <= limit


limiter = RedisLimiter(REDIS_URL) if REDIS_URL else MemoryLimiter()


def rate_limit(user_id: int):
    if not limiter.hit(user_id, RATE_PER_MIN):
        raise HTTPException(429, f"rate limit: {RATE_PER_MIN}/min")
