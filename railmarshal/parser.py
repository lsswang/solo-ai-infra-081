"""键值对增量词法解析器（运行于普通 CPU，纯字节状态机）。

设计要点
--------
* 逐字节推进，但对外接受任意大小的数据块：零字节块、单字节流、在反斜
  杠转义中间、引号边界或 UTF-8 多字节货名中间切开的块都只改变喂入边
  界，不改变最终记录序列——任意切分与整段直读严格重合。
* 转义与引号状态、半截字段与半截记录都跨 ``feed`` 保留；只在完整的记
  录符边界产出记录。
* 引号未闭合、字段缺等号等坏记录不抛异常，标记 ``malformed`` 后跳过，
  并精确衔接到下一个记录符边界继续解析。
* 每次 ``feed`` 在入口把跨块状态复制进本次私有的局部缓冲，出口整体回
  写，单字节流与大块流走完全相同的状态转移，杜绝对象别名污染。
"""

from __future__ import annotations

from dataclasses import dataclass

from .record import BACKSLASH, EQ, ESCAPABLE, PIPE, QUOTE, RS, unescape

_COMPACT_LIMIT = 1 << 20  # 滞留缓冲超过 1 MiB 才在记录边界做一次搬移
_BAD_KEY = b""           # fields 中键为空字节串表示“缺等号”的坏字段


@dataclass
class ParsedRecord:
    fields: dict            # 键 -> 已解码、已反转义的值（字符串）
    raw: bytes              # 记录在线路上的原始字节（不含记录符）
    malformed: bool = False


class IncrementalParser:
    """把电报字节流增量切分为 :class:`ParsedRecord`。"""

    def __init__(self) -> None:
        self._buf = bytearray()
        self._base = 0

        # 记录内词法状态（跨 feed 保留）
        self._in_quotes = False
        self._escaped = False
        self._cur = b""
        self._key = b""
        self._fields: list[tuple[bytes, bytes, bool]] = []
        self._saw_field = False
        self._bad = False

        # 统计
        self.records_total = 0        # 非空记录数（含坏记录）
        self.records_empty = 0        # 零字节空块（连续记录符）
        self.records_malformed = 0
        self.incomplete_at_finish = 0

    def _build(self, fields, bad: bool, raw: bytes) -> ParsedRecord:
        malformed = bad
        decoded: dict = {}
        for key, value, unterminated in fields:
            if unterminated or key == _BAD_KEY:
                malformed = True
            if key == _BAD_KEY:
                continue
            payload = unescape(value)
            try:
                decoded[key.decode("ascii")] = payload.decode("utf-8")
            except UnicodeDecodeError:
                malformed = True
                decoded[key.decode("ascii", "replace")] = payload.decode(
                    "utf-8", "replace"
                )
        return ParsedRecord(fields=decoded, raw=raw, malformed=malformed)

    def feed(self, chunk: bytes) -> list[ParsedRecord]:
        """喂入任意长度（含零长度）的字节块，返回本次收口的完整记录。"""
        # 只扫描本次新追加的切片；记录符之前的字节已消费，绝不重扫
        start = len(self._buf)
        if chunk:
            self._buf.extend(chunk)
        buf = self._buf
        out: list[ParsedRecord] = []

        # 入口：跨块词法状态复制进本次 feed 的私有缓冲
        base = self._base
        in_quotes = self._in_quotes
        escaped = self._escaped
        cur = bytearray(self._cur)
        key = bytearray(self._key)
        fields = list(self._fields)
        saw_field = self._saw_field
        bad = self._bad

        i = start
        n = len(buf)

        while i < n:
            b = buf[i]
            i += 1

            if in_quotes:
                if b == RS:
                    # 记录符永远终结记录：引号未闭合即坏记录，
                    # 落到下方 RS 收口逻辑完成坏记录提交并恢复边界
                    bad = True
                    in_quotes = False
                else:
                    if escaped:
                        # 仅 " | = \ 是合法转义；其它字符保留反斜杠原样
                        if b in ESCAPABLE:
                            cur.append(b)
                        else:
                            cur.append(BACKSLASH)
                            cur.append(b)
                        escaped = False
                    elif b == BACKSLASH:
                        escaped = True
                    elif b == QUOTE:
                        in_quotes = False
                    else:
                        cur.append(b)  # 引号内的 | = 一律作为普通字节
                    continue

            if b == RS:
                record_empty = (
                    not saw_field and not cur and not key and not fields
                )
                if record_empty:
                    self.records_empty += 1
                else:
                    if key:
                        fields.append((bytes(key), bytes(cur), in_quotes))
                        if in_quotes:
                            bad = True
                    elif cur or saw_field:
                        fields.append((_BAD_KEY, bytes(cur), False))
                        bad = True
                    self.records_total += 1
                    rec = self._build(fields, bad, bytes(buf[base:i - 1]))
                    if rec.malformed:
                        self.records_malformed += 1
                    out.append(rec)

                # 记录级复位（本次 feed 的私有对象，不影响已产出记录）
                in_quotes = False
                escaped = False
                cur = bytearray()
                key = bytearray()
                fields = []
                saw_field = False
                bad = False

                base = i
                if base >= _COMPACT_LIMIT:
                    del buf[:base]
                    base = 0
                    i = 0
                    n = len(buf)
                continue

            if b == PIPE:
                if not saw_field and not cur and not key:
                    continue  # 记录开头的多余竖线，宽容忽略
                if key:
                    fields.append((bytes(key), bytes(cur), in_quotes))
                    if in_quotes:
                        bad = True
                else:
                    fields.append((_BAD_KEY, bytes(cur), False))
                    bad = True
                cur = bytearray()
                key = bytearray()
                in_quotes = False
                saw_field = True
                continue

            if b == EQ:
                if not key:
                    # 第一个等号：当前 cur 的副本作为键名，cur 独立清空，
                    # 二者绝不共享底层缓冲
                    key = bytearray(cur)
                    cur = bytearray()
                else:
                    cur.append(b)  # 值中裸等号作为普通字节
                continue

            if b == QUOTE:
                # 紧贴等号的值起始引号；其它位置的裸引号按坏记录保留字节
                if key and not cur:
                    in_quotes = True
                else:
                    bad = True
                    cur.append(b)
                continue

            cur.append(b)

        # 出口：本次私有状态整体回写，供下一次 feed 继承
        self._base = base
        self._in_quotes = in_quotes
        self._escaped = escaped
        self._cur = bytes(cur)
        self._key = bytes(key)
        self._fields = fields
        self._saw_field = saw_field
        self._bad = bad
        return out

    def finish(self) -> list[ParsedRecord]:
        """收口：流末尾仍未结束的半截记录按残缺跳过，不计入有效流水。"""
        had_tail = (
            self._base < len(self._buf)
            and (self._saw_field or self._cur or self._key)
        )
        if had_tail:
            self.incomplete_at_finish += 1
            self.records_malformed += 1
        self._buf = bytearray()
        self._base = 0
        self._in_quotes = False
        self._escaped = False
        self._cur = b""
        self._key = b""
        self._fields = []
        self._saw_field = False
        self._bad = False
        return []


def parse_all(data: bytes) -> list[ParsedRecord]:
    """整段直读基线：一次喂入全部字节。"""
    parser = IncrementalParser()
    records = parser.feed(data)
    records.extend(parser.finish())
    return records
