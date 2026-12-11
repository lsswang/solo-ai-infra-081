"""频道级幂等去重结构。

两种实现共用 :data:`NEW`/:data:`DUP`/:data:`CONFLICT` 状态约定：

* :class:`BitmapWindowDeduper`——定长滑窗位图叠加溢出散列表。窗口内查
  重 O(1)，窗口外老序号由溢出表兜底，吞吐稳健；大跨度老包回放的内存
  代价集中在溢出表。
* :class:`IntervalDeduper`——把已见序号合并为有序闭区间，高密回放与超
  长流水下极省内存；乱序空洞密集时区间拆并带来额外算力。

二者都永久保留每个已见序号的载荷指纹（CRC32）：重复且同指纹静默丢弃，
重复且指纹不同判定为篡改冲突，且绝不覆盖原始确认电报的指纹。
"""

from __future__ import annotations

import bisect
import zlib
from typing import Protocol

NEW = "new"
DUP = "dup"
CONFLICT = "conflict"


def fingerprint_of(raw: bytes) -> int:
    """载荷指纹：对记录原始字节取 CRC32（zlib 为 C 实现，吞吐很高）。"""
    return zlib.crc32(raw) & 0xFFFFFFFF


class Deduper(Protocol):
    def check(self, seq: int, fingerprint: int) -> tuple[str, int]:
        """返回 (状态, 该序号已存指纹)；NEW 时存入并登记序号。"""
        ...

    def seen_count(self) -> int: ...

    def snapshot(self) -> dict: ...

    @classmethod
    def restore(cls, state: dict) -> "Deduper": ...


# --------------------------------------------------------------------- #
# 实现一：定长滑窗位图 + 溢出散列表
# --------------------------------------------------------------------- #
class BitmapWindowDeduper:
    """窗口覆盖 ``[hi-W+1, hi]``。

    * 位图位与环形指纹槽都按 ``seq % W`` 寻址：窗口恰为 W 个连续序号，
      窗内不会撞槽；序号滑出窗口左沿时指纹沉淀进溢出散列表。
    * 单调推进、乱序补洞均为 O(1)；只有序号大跳变（越过整个窗口）时
      才扫描一次位图做沉淀。
    """

    def __init__(self, window_bits: int = 4096) -> None:
        if window_bits <= 0:
            raise ValueError("window_bits 必须为正整数")
        self.w = window_bits
        self.hi = -1
        self.bitmap = 0                    # 位 k = 槽 k 内有在窗成员
        self.ring: list[int | None] = [None] * window_bits
        self.overflow: dict[int, int] = {}

    def _sediment_range(self, lo: int, hi: int) -> None:
        """把序号闭区间 [lo, hi] 中仍在窗（位图有位）的成员沉淀进溢出表。"""
        w = self.w
        for s in range(lo, hi + 1):
            slot = s % w
            if self.bitmap & (1 << slot):
                fp = self.ring[slot]
                if fp is not None:
                    self.overflow[s] = fp
                    self.ring[slot] = None
                    self.bitmap &= ~(1 << slot)

    def check(self, seq: int, fingerprint: int) -> tuple[str, int]:
        w = self.w
        slot = seq % w

        if self.hi < 0 or seq > self.hi:
            if self.hi >= 0:
                old_low = self.hi - w + 1
                new_low = seq - w + 1
                if new_low > old_low:
                    # 实际滑出窗口左沿的序号：[old_low, new_low-1]
                    self._sediment_range(old_low, min(self.hi, new_low - 1))
            self.hi = seq
            self.ring[slot] = fingerprint
            self.bitmap |= 1 << slot
            return NEW, fingerprint

        low = self.hi - w + 1
        if seq >= low:
            bit = 1 << slot
            if self.bitmap & bit:
                stored = self.ring[slot]
                if stored is None:
                    stored = -1
                return (DUP if stored == fingerprint else CONFLICT), stored
            # 窗内空洞回填
            self.ring[slot] = fingerprint
            self.bitmap |= bit
            return NEW, fingerprint

        stored = self.overflow.get(seq)
        if stored is None:
            self.overflow[seq] = fingerprint
            return NEW, fingerprint
        return (DUP if stored == fingerprint else CONFLICT), stored

    def seen_count(self) -> int:
        return bin(self.bitmap).count("1") + len(self.overflow)

    def snapshot(self) -> dict:
        return {
            "type": "bitmap",
            "window": self.w,
            "hi": self.hi,
            "bitmap": self.bitmap,
            "ring": self.ring,
            "overflow": self.overflow,
        }

    @classmethod
    def restore(cls, state: dict) -> "BitmapWindowDeduper":
        obj = cls(window_bits=state.get("window", 4096))
        obj.hi = state["hi"]
        obj.bitmap = state["bitmap"]
        obj.ring = list(state["ring"])
        # JSON 往返会把整数键转成字符串，这里还原
        obj.overflow = {int(k): v for k, v in state["overflow"].items()}
        return obj


# --------------------------------------------------------------------- #
# 实现二：有序闭区间
# --------------------------------------------------------------------- #
class IntervalDeduper:
    """已见序号维护为互不相交的有序闭区间 ``[lo, hi]``，另存指纹表。"""

    def __init__(self) -> None:
        self.lo_ends: list[int] = []
        self.hi_ends: list[int] = []
        self.fingerprints: dict[int, int] = {}

    def check(self, seq: int, fingerprint: int) -> tuple[str, int]:
        stored = self.fingerprints.get(seq)
        if stored is not None:
            return (DUP if stored == fingerprint else CONFLICT), stored

        self.fingerprints[seq] = fingerprint
        lo_ends = self.lo_ends
        hi_ends = self.hi_ends
        # 找最后一个 lo <= seq 的区间
        idx = bisect.bisect_right(lo_ends, seq) - 1

        left_merge = idx >= 0 and hi_ends[idx] == seq - 1
        right_idx = idx + 1
        right_merge = right_idx < len(lo_ends) and lo_ends[right_idx] == seq + 1

        if left_merge and right_merge:
            hi_ends[idx] = hi_ends[right_idx]
            del lo_ends[right_idx]
            del hi_ends[right_idx]
        elif left_merge:
            hi_ends[idx] = seq
        elif right_merge:
            lo_ends[right_idx] = seq
        else:
            insert_at = max(idx + 1, 0)
            lo_ends.insert(insert_at, seq)
            hi_ends.insert(insert_at, seq)
        return NEW, fingerprint

    def seen_count(self) -> int:
        return len(self.fingerprints)

    def snapshot(self) -> dict:
        return {
            "type": "interval",
            "lo_ends": self.lo_ends,
            "hi_ends": self.hi_ends,
            "fingerprints": self.fingerprints,
        }

    @classmethod
    def restore(cls, state: dict) -> "IntervalDeduper":
        obj = cls()
        obj.lo_ends = list(state["lo_ends"])
        obj.hi_ends = list(state["hi_ends"])
        obj.fingerprints = {int(k): v for k, v in state["fingerprints"].items()}
        return obj


DEDUPER_TYPES = {
    "bitmap": BitmapWindowDeduper,
    "interval": IntervalDeduper,
}


def restore_deduper(state: dict) -> Deduper:
    return DEDUPER_TYPES[state["type"]].restore(state)
