"""第三路：单核性能与内存基准。

场景：35,000 条独立电报 + 25%（8,750 条）乱序重播，按 8 KiB 增量块喂入，
模拟真实信道的任意边界。硬性门槛：
  * 端到端墙钟 ≤ 1400 ms
  * 进程内存峰值 ≤ 180 MiB
并单独亮出词法反转义阶段与去重状态维护阶段的用时。

用法：
  python -m railmarshal.benchmark            # 软运行，仅打印
  python -m railmarshal.benchmark --strict   # 超门槛以非零码退出
"""

from __future__ import annotations

import argparse
import resource
import sys
import time

from .service import TelegramService
from .tests.common import build_benchmark_stream

N_UNIQUE = 35_000
REPLAY_RATIO = 0.25
CHUNK = 8 * 1024
TIME_BUDGET_MS = 1400.0
MEM_BUDGET_MIB = 180.0


def _peak_rss_mib() -> float:
    # Linux：ru_maxrss 单位为 KiB
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0


def run(deduper_type: str = "bitmap") -> dict:
    _, stream, meta, n_replay = build_benchmark_stream(
        N_UNIQUE, replay_ratio=REPLAY_RATIO
    )
    expected_cars = sum(m["cars"] for m in meta)

    svc = TelegramService(deduper_type=deduper_type)
    svc.enable_timing()

    t0 = time.perf_counter()
    pos = 0
    n = len(stream)
    while pos < n:
        svc.feed(stream[pos:pos + CHUNK])
        pos += CHUNK
    svc.finish()
    wall = (time.perf_counter() - t0) * 1000.0

    # 正确性护栏：性能测试也必须数字精确
    assert svc.telegram_count == N_UNIQUE, svc.telegram_count
    assert svc.duplicate_dropped == n_replay, svc.duplicate_dropped
    assert svc.total_cars == expected_cars

    return {
        "backend": deduper_type,
        "stream_bytes": n,
        "unique": N_UNIQUE,
        "replay": n_replay,
        "wall_ms": wall,
        "lex_ms": svc.lex_ms,
        "dedupe_ms": svc.dedupe_ms,
        "other_ms": wall - svc.lex_ms - svc.dedupe_ms,
        "telegram_count": svc.telegram_count,
        "duplicate_dropped": svc.duplicate_dropped,
        "total_cars": svc.total_cars,
        "peak_mib": _peak_rss_mib(),
        "channels": len(svc.channels),
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--strict", action="store_true", help="超门槛则非零退出")
    ap.add_argument(
        "--backend", choices=("bitmap", "interval"), default="bitmap"
    )
    args = ap.parse_args()

    r = run(args.backend)
    print("=" * 64)
    print("调车电报增量解析 + 幂等去重 单核基准")
    print("=" * 64)
    print(f"去重后端         : {r['backend']}（频道数 {r['channels']}）")
    print(f"流量规模         : {r['unique']} 独立 + {r['replay']} 乱序重播"
          f"（{r['stream_bytes'] / 1024 / 1024:.2f} MiB，{CHUNK // 1024} KiB 增量块）")
    print("-" * 64)
    print(f"端到端墙钟       : {r['wall_ms']:8.2f} ms   预算 {TIME_BUDGET_MS:.0f} ms")
    print(f"  词法切分/反转义: {r['lex_ms']:8.2f} ms")
    print(f"  去重状态维护   : {r['dedupe_ms']:8.2f} ms")
    print(f"  块调度/其它    : {r['other_ms']:8.2f} ms")
    print(f"内存峰值(RSS)    : {r['peak_mib']:8.2f} MiB  预算 {MEM_BUDGET_MIB:.0f} MiB")
    print("-" * 64)
    print(f"流水电报         : {r['telegram_count']}（去重后）")
    print(f"静默丢弃重播     : {r['duplicate_dropped']}")
    print(f"累计车皮         : {r['total_cars']}")

    ok_time = r["wall_ms"] <= TIME_BUDGET_MS
    ok_mem = r["peak_mib"] <= MEM_BUDGET_MIB
    print("-" * 64)
    print(f"耗时门槛 {'达标 ✔' if ok_time else '超标 ✘'}")
    print(f"内存门槛 {'达标 ✔' if ok_mem else '超标 ✘'}")

    if args.strict and not (ok_time and ok_mem):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
