"""老解析器：刻意保留两个历史缺陷，供对照测试复现。

缺陷一：直接拿竖线硬劈字段。货品名里的转义引号与竖线（例如
``goods="轴承\\"6205\|套件"``）会被劈成多段，键值错位、字段错裂。

缺陷二：只比对紧邻上一条序号去重（每频道只记最后一个序号）。信道抖动
造成跨多条回放的旧电报时，旧序号 != 当前末号，被当成新报再次累加车
皮，同一列车的车皮数被算成双倍（甚至更多倍）。
"""

from __future__ import annotations

from .record import F_CARS, F_CHAN, F_SEQ, RS


def legacy_split_records(stream: bytes) -> list[dict]:
    """硬劈记录符与竖线，不识别引号与转义。"""
    out: list[dict] = []
    for raw in stream.split(bytes([RS])):
        if not raw:
            continue
        fields: dict = {}
        for part in raw.split(b"|"):
            if b"=" not in part:
                continue
            key, value = part.split(b"=", 1)
            try:
                fields[key.decode("ascii")] = value.decode("utf-8")
            except UnicodeDecodeError:
                fields[key.decode("ascii", "replace")] = value.decode(
                    "utf-8", "replace"
                )
        if fields:
            out.append(fields)
    return out


class LegacyLastSeqDeduper:
    """每频道只记最后见过的序号（末号去重），无载荷指纹概念。"""

    def __init__(self) -> None:
        self._last_seq: dict[str, int] = {}
        self.total_cars = 0
        self.telegram_count = 0

    def ingest(self, stream: bytes) -> tuple[int, int]:
        for fields in legacy_split_records(stream):
            if F_CHAN not in fields or F_SEQ not in fields or F_CARS not in fields:
                continue
            try:
                seq = int(fields[F_SEQ])
                cars = int(fields[F_CARS])
            except ValueError:
                continue
            channel = fields[F_CHAN]
            if self._last_seq.get(channel) == seq:
                continue  # 仅能挡住“紧邻重放”
            self._last_seq[channel] = seq
            self.total_cars += cars
            self.telegram_count += 1
        return self.total_cars, self.telegram_count
