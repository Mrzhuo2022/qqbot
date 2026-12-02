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
        if self.max_calls <= 0:
            return False
        now = time.monotonic()
        if now >= self._next_cleanup:
            cutoff = now - self.per_seconds
            self._hits = {key: hits for key, hits in self._hits.items() if hits[-1] >= cutoff}
            self._next_cleanup = now + max(1, self.per_seconds)
        hits = self._hits.setdefault(key, deque())
        while hits and now - hits[0] > self.per_seconds:
            hits.popleft()
        if len(hits) >= self.max_calls:
            return False
        hits.append(now)
        return True
