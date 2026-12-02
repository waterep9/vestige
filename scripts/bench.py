#!/usr/bin/env python
"""基础压测：闭包计算、请求受理、批量删除吞吐。

用法（服务已启动）：
    python scripts/bench.py --base http://127.0.0.1:8080 --subjects 60
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import sqlite3
import statistics
import threading
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]


def token_from_disk() -> str:
    candidates = sorted(glob.glob(str(ROOT / "data" / "*.token")))
    if not candidates:
        raise SystemExit("找不到令牌文件，请先 python -m vestige.cli seed")
    return Path(candidates[-1]).read_text(encoding="utf-8").strip()


def percentiles(samples: list[float]) -> dict:
    ordered = sorted(samples)
    def pick(p: float) -> float:
        idx = min(len(ordered) - 1, int(len(ordered) * p))
        return ordered[idx] * 1000
    return {
        "n": len(ordered),
        "p50_ms": round(pick(0.50), 2),
        "p95_ms": round(pick(0.95), 2),
        "p99_ms": round(pick(0.99), 2),
        "max_ms": round(ordered[-1] * 1000, 2),
        "mean_ms": round(statistics.mean(ordered) * 1000, 2),
    }


def run_concurrent(base: str, token: str, path: str, method: str, total: int, concurrency: int, body=None):
    latencies: list[float] = []
    marks: list[tuple[float, float]] = []
    errors: list[str] = []
    lock = threading.Lock()
    per_thread = max(1, total // concurrency)
    barrier = threading.Barrier(concurrency)

    def worker() -> None:
        client = httpx.Client(base_url=base, timeout=60.0, headers={"Authorization": f"Bearer {token}"})
        local: list[float] = []
        local_errors: list[str] = []
        barrier.wait()
        for _ in range(per_thread):
            started = time.perf_counter()
            try:
                response = client.request(method, path, json=body)
                if response.status_code >= 400:
                    local_errors.append(f"{response.status_code} {response.text[:120]}")
            except Exception as exc:  # noqa: BLE001
                local_errors.append(str(exc))
            finished = time.perf_counter()
            local.append(finished - started)
            marks.append((started, finished))
        with lock:
            latencies.extend(local)
            errors.extend(local_errors)
        client.close()

    threads = [threading.Thread(target=worker) for _ in range(concurrency)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    # 用每请求的首尾时间戳算真实压测窗口，排除线程启动与连接建立的开销
    elapsed = max(end for _, end in marks) - min(start for start, _ in marks) if marks else 0.0
    return {
        "requests": len(latencies),
        "seconds": round(elapsed, 2),
        "rps": round(len(latencies) / elapsed, 1),
        "errors": len(errors),
        "sample_error": errors[0] if errors else "",
        **percentiles(latencies),
    }


def seed_bench_subjects(db_path: str, count: int) -> int:
    """直接写入 SQLite 造压测数据：HTTP 层没有"写记录"的入口，这是唯一可行的做法。"""
    conn = sqlite3.connect(db_path)
    inserted = 0
    try:
        datasets = conn.execute(
            "SELECT d.id, s.id FROM datasets d JOIN systems s ON s.id = d.system_id"
        ).fetchall()
        conn.execute("PRAGMA foreign_keys = ON")
        for index in range(count):
            subject = f"bench{index}@example.com"
            for offset, (dataset_id, system_id) in enumerate(datasets):
                conn.execute(
                    "INSERT OR REPLACE INTO subject_records (id, system_id, dataset_id, subject_key,"
                    " payload, restricted, created_at) VALUES (?, ?, ?, ?, ?, 0, ?)",
                    (
                        f"bench_{index}_{offset}",
                        system_id,
                        dataset_id,
                        subject,
                        json.dumps({"email": subject, "phone": "13800001111"}, ensure_ascii=False),
                        time.time(),
                    ),
                )
                inserted += 1
        conn.commit()
    finally:
        conn.close()
    return inserted


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base", default=os.environ.get("VESTIGE_BASE_URL", "http://127.0.0.1:8080"))
    parser.add_argument("--token", default=os.environ.get("VESTIGE_TOKEN", ""))
    parser.add_argument("--db", default=os.environ.get("VESTIGE_DB", str(ROOT / "data" / "vestige.db")))
    parser.add_argument("--requests", type=int, default=200)
    parser.add_argument("--concurrency", type=int, default=8)
    parser.add_argument("--subjects", type=int, default=60)
    args = parser.parse_args()
    token = args.token or token_from_disk()

    client = httpx.Client(base_url=args.base, timeout=60.0, headers={"Authorization": f"Bearer {token}"})
    print(f"服务: {args.base}")
    print(f"数据: {args.db}")
    meta = client.get("/api/meta").json()
    print(f"版本: {meta['version']}\n")

    print("== 1. 血缘闭包（GET /api/catalog/impact，concurrency=%d）==" % args.concurrency)
    closure = run_concurrent(args.base, token, "/api/catalog/impact", "GET", args.requests, args.concurrency)
    print(json.dumps(closure, ensure_ascii=False))

    print("\n== 2. 请求受理（POST /api/requests，concurrency=%d）==" % args.concurrency)
    body = {"type": "erase", "subject_key": "bench-intake@example.com", "options": {"withdraw_consents": True}}
    intake = run_concurrent(args.base, token, "/api/requests", "POST", args.requests, args.concurrency, body)
    print(json.dumps(intake, ensure_ascii=False))

    print(f"\n== 3. 批量删除吞吐（{args.subjects} 个主体）==")
    rows = seed_bench_subjects(args.db, args.subjects)
    print(f"注入记录: {rows} 行")
    started = time.perf_counter()
    created = client.get("/api/requests?status=received&limit=200").json()["items"]
    pending_ids = [item["id"] for item in created if item["subject_digest"]][: args.subjects]
    dispatched = 0
    for request_id in pending_ids:
        detail = client.get(f"/api/requests/{request_id}").json()["request"]
        if detail["status"] != "received":
            continue
        client.post(f"/api/requests/{request_id}/triage")
        client.post(f"/api/requests/{request_id}/plan")
        client.post(f"/api/requests/{request_id}/dispatch")
        dispatched += 1
    for _ in range(10):
        result = client.post("/api/execution/run", json={"drain": True}).json()
        if not result.get("claimed"):
            break
    pipeline = time.perf_counter() - started
    print(f"推进请求: {dispatched} 个，耗时 {pipeline:.2f}s，行吞吐 {rows / pipeline:.0f} 行/s")

    print("\n== 4. 队列余量 ==")
    print(json.dumps(client.get("/api/execution/queue").json()["rollup"], ensure_ascii=False))
    client.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
