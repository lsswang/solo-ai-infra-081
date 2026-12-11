"""一键交付验证：三路齐过。

第一路  解析/去重正确性（含老缺陷复现、断流续灌）
第二路  派单台裁决与历史令只读
第三路  单核性能与内存门槛（含词法/去重分阶段计时）
"""

from __future__ import annotations

import sys
import unittest

from .benchmark import MEM_BUDGET_MIB, TIME_BUDGET_MS, run


def main() -> int:
    print("#" * 70)
    print("# 第一路 + 第二路：功能正确性")
    print("#" * 70)
    loader = unittest.TestLoader()
    suite = loader.discover("railmarshal/tests", pattern="test_*.py")
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    if not result.wasSuccessful():
        return 1

    print("\n" + "#" * 70)
    print("# 第三路：性能与内存（单核）")
    print("#" * 70)
    r = run("bitmap")
    print(f"端到端 {r['wall_ms']:.2f} ms / 预算 {TIME_BUDGET_MS:.0f} ms")
    print(f"  词法反转义 {r['lex_ms']:.2f} ms | 去重维护 {r['dedupe_ms']:.2f} ms")
    print(f"内存峰值 {r['peak_mib']:.2f} MiB / 预算 {MEM_BUDGET_MIB:.0f} MiB")
    print(f"流水 {r['telegram_count']} 条 | 丢弃重播 {r['duplicate_dropped']} "
          f"| 车皮 {r['total_cars']}")

    ok = r["wall_ms"] <= TIME_BUDGET_MS and r["peak_mib"] <= MEM_BUDGET_MIB
    print("\n三路验证：", "全部通过 ✔" if ok else "性能门槛未过 ✘")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
