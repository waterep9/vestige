"""Prometheus 文本指标：请求、任务、复检、证据链健康度。

刻意不引入 prometheus_client：需要的只是 6 个计数器 + 1 个直方图，
自己维护一个线程安全的注册表可以省掉一个依赖，也让容器镜像更小。
"""

from __future__ import annotations

import threading
from collections import defaultdict

BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0)


class Metrics:
    def __init__(self):
        self._lock = threading.Lock()
        self._counters: dict[tuple[str, tuple], float] = defaultdict(float)
        self._hist: dict[tuple[str, tuple], list[float]] = defaultdict(lambda: [0.0] * (len(BUCKETS) + 2))

    def inc(self, name: str, labels: dict | None = None, value: float = 1.0) -> None:
        key = (name, tuple(sorted((labels or {}).items())))
        with self._lock:
            self._counters[key] += value

    def observe(self, name: str, seconds: float, labels: dict | None = None) -> None:
        key = (name, tuple(sorted((labels or {}).items())))
        with self._lock:
            row = self._hist[key]
            row[-1] += seconds
            row[-2] += 1
            for idx, bound in enumerate(BUCKETS):
                if seconds <= bound:
                    row[idx] += 1
                    break

    def render(self) -> str:
        lines: list[str] = []
        with self._lock:
            counters = dict(self._counters)
            hist = dict(self._hist)
        for (name, labels), value in sorted(counters.items()):
            lines.append(f"{name}{_fmt(labels)} {_num(value)}")
        for (name, labels), row in sorted(hist.items()):
            cumulative = 0.0
            for idx, bound in enumerate(BUCKETS):
                cumulative += row[idx]
                lines.append(f"{name}_bucket{_fmt(labels, ('le', bound))} {_num(cumulative)}")
            lines.append(f"{name}_bucket{_fmt(labels, ('le', '+Inf'))} {_num(row[-2])}")
            lines.append(f"{name}_count{_fmt(labels)} {_num(row[-2])}")
            lines.append(f"{name}_sum{_fmt(labels)} {_num(row[-1])}")
        return "\n".join(lines) + "\n"

    def reset(self) -> None:
        with self._lock:
            self._counters.clear()
            self._hist.clear()


def _fmt(labels: tuple, extra: tuple | None = None) -> str:
    pairs = list(labels) + ([extra] if extra else [])
    if not pairs:
        return ""
    inner = ",".join(f'{k}="{v}"' for k, v in pairs)
    return "{" + inner + "}"


def _num(value: float) -> str:
    if value == int(value):
        return str(int(value))
    return f"{value:.6f}".rstrip("0").rstrip(".")
