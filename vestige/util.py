"""通用工具：ID、时间、稳定哈希、令牌桶。"""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import string
import threading
import time

ALPHABET = string.ascii_lowercase + string.digits


def new_id(prefix: str, size: int = 12) -> str:
    body = "".join(secrets.choice(ALPHABET) for _ in range(size))
    return f"{prefix}_{body}"


def now() -> float:
    """统一时间源，测试可 monkeypatch。"""
    return time.time()


def canonical_json(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def sha256_hex(data: str | bytes) -> str:
    if isinstance(data, str):
        data = data.encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def digest_payload(payload) -> str:
    return sha256_hex(canonical_json(payload))


def subject_digest(subject_key: str) -> str:
    """数据主体外部标识不以明文落库/落日志，只保留摘要用于对账与证据。"""
    return sha256_hex("vestige.subject:" + subject_key.strip().lower())


def constant_time_eq(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode(), b.encode())


def clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


class TokenBucket:
    """线程安全的令牌桶：按调用方 key 独立计费。

    只做单进程内的入口限流，不是分布式限流器——README 的取舍章节说明了
    为什么在"合规控制台"场景下单进程令牌桶已经够用。
    """

    def __init__(self, capacity: int, refill_per_second: float, clock=now):
        self.capacity = float(capacity)
        self.refill_per_second = float(refill_per_second)
        self.clock = clock
        self._lock = threading.Lock()
        self._buckets: dict[str, tuple[float, float]] = {}

    def allow(self, key: str, cost: float = 1.0) -> tuple[bool, float]:
        with self._lock:
            ts = self.clock()
            tokens, stamp = self._buckets.get(key, (self.capacity, ts))
            tokens = min(self.capacity, tokens + (ts - stamp) * self.refill_per_second)
            if tokens >= cost:
                self._buckets[key] = (tokens - cost, ts)
                return True, 0.0
            self._buckets[key] = (tokens, ts)
            wait = (cost - tokens) / self.refill_per_second if self.refill_per_second else 60.0
            return False, wait

    def reset(self) -> None:
        with self._lock:
            self._buckets.clear()
