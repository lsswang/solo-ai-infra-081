"""键值对增量解析与幂等去重服务。

职责串联
--------
1. 接收任意边界的字节块，交给 :class:`IncrementalParser` 增量词法解析；
2. 按频道逻辑序号去重：同载荷重播静默丢弃，同序号载荷篡改单独报警且
   护住原始确认电报，坏记录跳过并衔接下一条完整记录；
3. 累计全路车皮数与电报流水，支持去重态快照落盘、停机后续灌旧包，
   总车皮数与流水严格吻合。
"""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from time import perf_counter_ns

from .dedupe import (
    CONFLICT,
    DUP,
    NEW,
    BitmapWindowDeduper,
    Deduper,
    fingerprint_of,
    restore_deduper,
)
from .parser import IncrementalParser, ParsedRecord
from .record import F_CARS, F_CHAN, F_SEQ, REQUIRED_FIELDS


@dataclass
class ConflictAlarm:
    channel: str
    seq: int
    original_fingerprint: int
    replay_fingerprint: int
    train: str | None


@dataclass
class Acceptance:
    """一条被接受（NEW 且结构合法）的电报信息。"""

    channel: str
    seq: int
    train: str
    cars: int
    raw: bytes
    fields: dict
    fingerprint: int


@dataclass
class FeedReport:
    accepted: list[Acceptance] = field(default_factory=list)
    duplicate_dropped: int = 0
    conflicts: list[ConflictAlarm] = field(default_factory=list)
    malformed_skipped: int = 0
    empty_blocks: int = 0
    incomplete_skipped: int = 0

    @property
    def seen(self) -> int:
        return (
            len(self.accepted)
            + self.duplicate_dropped
            + len(self.conflicts)
            + self.malformed_skipped
        )


class TelegramService:
    def __init__(
        self,
        deduper_type: str = "bitmap",
        window_bits: int = 4096,
    ) -> None:
        if deduper_type not in ("bitmap", "interval"):
            raise ValueError(f"未知去重后端: {deduper_type}")
        self._deduper_type = deduper_type
        self._deduper_params = {"window_bits": window_bits}
        self.parser = IncrementalParser()
        # 频道 -> 去重器
        self.channels: dict[str, Deduper] = {}
        # 全局统计
        self.total_cars = 0
        self.telegram_count = 0          # 去重后有效电报流水条数
        self.duplicate_dropped = 0
        self.malformed_skipped = 0
        self.conflict_alarms: list[ConflictAlarm] = []
        # 分阶段计时（纳秒），仅在 enable_timing 后累计
        self.timing_enabled = False
        self.lex_ns = 0                  # 词法切分 + 反转义
        self.dedupe_ns = 0               # 指纹 + 去重状态维护

    def enable_timing(self) -> None:
        self.timing_enabled = True

    @property
    def lex_ms(self) -> float:
        return self.lex_ns / 1e6

    @property
    def dedupe_ms(self) -> float:
        return self.dedupe_ns / 1e6

    # ------------------------------------------------------------------ #
    def _deduper_for(self, channel: str) -> Deduper:
        d = self.channels.get(channel)
        if d is None:
            if self._deduper_type == "interval":
                from .dedupe import IntervalDeduper

                d = IntervalDeduper()
            else:
                d = BitmapWindowDeduper(self._deduper_params["window_bits"])
            self.channels[channel] = d
        return d

    def feed(self, chunk: bytes) -> FeedReport:
        report = FeedReport()
        if self.timing_enabled:
            t0 = perf_counter_ns()
            records = self.parser.feed(chunk)
            t1 = perf_counter_ns()
            for rec in records:
                self._handle_record(rec, report)
            t2 = perf_counter_ns()
            self.lex_ns += t1 - t0
            self.dedupe_ns += t2 - t1
        else:
            records = self.parser.feed(chunk)
            for rec in records:
                self._handle_record(rec, report)
        return report

    def finish(self) -> FeedReport:
        report = FeedReport()
        self.parser.finish()
        report.incomplete_skipped = self.parser.incomplete_at_finish
        return report

    # ------------------------------------------------------------------ #
    def _handle_record(self, rec: ParsedRecord, report: FeedReport) -> None:
        if rec.malformed:
            self.malformed_skipped += 1
            report.malformed_skipped += 1
            return

        f = rec.fields
        missing = [name for name in REQUIRED_FIELDS if name not in f]
        if missing:
            self.malformed_skipped += 1
            report.malformed_skipped += 1
            return
        try:
            seq = int(f[F_SEQ])
            cars = int(f[F_CARS])
        except ValueError:
            self.malformed_skipped += 1
            report.malformed_skipped += 1
            return
        if seq < 0 or cars < 0:
            self.malformed_skipped += 1
            report.malformed_skipped += 1
            return

        channel = f[F_CHAN]
        fp = fingerprint_of(rec.raw)
        deduper = self._deduper_for(channel)
        status, stored_fp = deduper.check(seq, fp)

        if status == DUP:
            self.duplicate_dropped += 1
            report.duplicate_dropped += 1
            return
        if status == CONFLICT:
            alarm = ConflictAlarm(
                channel=channel,
                seq=seq,
                original_fingerprint=stored_fp,
                replay_fingerprint=fp,
                train=f.get("train"),
            )
            self.conflict_alarms.append(alarm)
            report.conflicts.append(alarm)
            return

        # NEW：唯一会累加车皮与推进流水的分支
        self.total_cars += cars
        self.telegram_count += 1
        report.accepted.append(
            Acceptance(
                channel=channel,
                seq=seq,
                train=f.get("train", ""),
                cars=cars,
                raw=rec.raw,
                fields=dict(f),
                fingerprint=fp,
            )
        )

    # ------------------------------------------------------------------ #
    # 去重态持久化：停机快照 + 续灌
    # ------------------------------------------------------------------ #
    def snapshot(self) -> dict:
        return {
            "version": 1,
            "deduper_type": self._deduper_type,
            "deduper_params": self._deduper_params,
            "channels": {ch: d.snapshot() for ch, d in self.channels.items()},
            "total_cars": self.total_cars,
            "telegram_count": self.telegram_count,
            "duplicate_dropped": self.duplicate_dropped,
            "malformed_skipped": self.malformed_skipped,
            "parser_stats": {
                "records_total": self.parser.records_total,
                "records_empty": self.parser.records_empty,
                "records_malformed": self.parser.records_malformed,
                "incomplete_at_finish": self.parser.incomplete_at_finish,
            },
            "conflict_alarms": [a.__dict__ for a in self.conflict_alarms],
        }

    def save(self, path: str | os.PathLike) -> None:
        payload = json.dumps(self.snapshot(), ensure_ascii=False).encode("utf-8")
        path = Path(path)
        fd, tmp = tempfile.mkstemp(prefix=path.name, dir=path.parent or ".")
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(payload)
            os.replace(tmp, path)
        except BaseException:
            os.unlink(tmp)
            raise

    @classmethod
    def restore(cls, state: dict) -> "TelegramService":
        svc = cls(
            deduper_type=state.get("deduper_type", "bitmap"),
            **state.get("deduper_params", {}),
        )
        svc.channels = {
            ch: restore_deduper(ch_state)
            for ch, ch_state in state["channels"].items()
        }
        svc.total_cars = state["total_cars"]
        svc.telegram_count = state["telegram_count"]
        svc.duplicate_dropped = state["duplicate_dropped"]
        svc.malformed_skipped = state["malformed_skipped"]
        stats = state.get("parser_stats", {})
        svc.parser.records_total = stats.get("records_total", 0)
        svc.parser.records_empty = stats.get("records_empty", 0)
        svc.parser.records_malformed = stats.get("records_malformed", 0)
        svc.parser.incomplete_at_finish = stats.get("incomplete_at_finish", 0)
        svc.conflict_alarms = [ConflictAlarm(**a) for a in state.get("conflict_alarms", [])]
        return svc

    @classmethod
    def load(cls, path: str | os.PathLike) -> "TelegramService":
        with open(path, "rb") as fh:
            return cls.restore(json.loads(fh.read().decode("utf-8")))
