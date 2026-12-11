"""铁路货运编组：电报增量解析、幂等去重与调车派单。"""

from .dedupe import (
    CONFLICT,
    DUP,
    NEW,
    BitmapWindowDeduper,
    IntervalDeduper,
    fingerprint_of,
    restore_deduper,
)
from .dispatch import DispatchConsole, DispatchOrder, Verdict
from .parser import IncrementalParser, ParsedRecord, parse_all
from .record import encode_record
from .service import Acceptance, ConflictAlarm, FeedReport, TelegramService

__all__ = [
    "IncrementalParser",
    "ParsedRecord",
    "parse_all",
    "encode_record",
    "BitmapWindowDeduper",
    "IntervalDeduper",
    "fingerprint_of",
    "restore_deduper",
    "NEW",
    "DUP",
    "CONFLICT",
    "TelegramService",
    "Acceptance",
    "ConflictAlarm",
    "FeedReport",
    "DispatchConsole",
    "DispatchOrder",
    "Verdict",
]
