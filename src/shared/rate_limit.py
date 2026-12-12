"""滑动窗口限流，保护 LLM 开销不被群友刷爆。"""

import time
from collections import deque


class RateLimiter:
    """同一 key 在 per_seconds 窗口内最多放行 max_calls 次。"""

    def __init__(self, max_calls: int, per_seconds: float):
        self.max_calls = max_calls
        self.per_seconds = per_seconds
        self._hits: dict[object, deque[float]] = {}
        self._next_cleanup = 0.0

    def check(self, key: object) -> bool:
        """放行返回 True 并记录；超限返回 False（不记录）。"""
        return check_all((self, key))

    def available(self, key: object, now: float) -> bool:
        if self.max_calls <= 0:
            return False
        if now >= self._next_cleanup:
            cutoff = now - self.per_seconds
            self._hits = {key: hits for key, hits in self._hits.items() if hits[-1] >= cutoff}
            self._next_cleanup = now + max(1, self.per_seconds)
        hits = self._hits.get(key, deque())
        while hits and now - hits[0] > self.per_seconds:
            hits.popleft()
        if not hits:
            self._hits.pop(key, None)
        return len(hits) < self.max_calls


def check_all(*quotas: tuple[RateLimiter, object]) -> bool:
    """同一事件循环中不让出控制权，全部配额通过才计数。"""
    now = time.monotonic()
    if not all(limiter.available(key, now) for limiter, key in quotas):
        return False
    for limiter, key in quotas:
        limiter._hits.setdefault(key, deque()).append(now)
    return True
