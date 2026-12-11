"""第一路：词法解析与去重正确性。

覆盖：零字节空块、逐字节切流、跨块反斜杠转义/引号边界/中文货名、
乱序回放消重、同序号篡改甄别、断流重播续接，并复现老解析器的字段
错裂与车皮翻倍。
"""

import json
import os
import random
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(__file__))))

from railmarshal import (  # noqa: E402
    BitmapWindowDeduper,
    CONFLICT,
    DUP,
    IncrementalParser,
    IntervalDeduper,
    NEW,
    TelegramService,
    parse_all,
)
from railmarshal.dedupe import fingerprint_of  # noqa: E402
from railmarshal.legacy import LegacyLastSeqDeduper, legacy_split_records  # noqa: E402
from railmarshal.record import RS, encode_record  # noqa: E402
from railmarshal.tests.common import (  # noqa: E402
    build_benchmark_stream,
    chunked,
    make_record_bytes,
    make_stream,
    random_chunk_sizes,
)


def run_incremental(data: bytes, sizes):
    parser = IncrementalParser()
    out = []
    for piece in chunked(data, sizes):
        out.extend(parser.feed(piece))
    out.extend(parser.finish())
    return out, parser


class LexerInvarianceTests(unittest.TestCase):
    def _assert_equal_baseline(self, data: bytes):
        baseline = parse_all(data)
        for seed in range(12):
            rng = random.Random(seed)
            sizes = random_chunk_sizes(rng, len(data))
            got, parser = run_incremental(data, sizes)
            self.assertEqual(
                [(r.fields, r.malformed) for r in got],
                [(r.fields, r.malformed) for r in baseline],
                f"切分不变性被破坏 seed={seed}",
            )
            self.assertEqual(len(got), len(baseline))

    def test_basic_kv_and_chinese_goods(self):
        data = make_stream([
            make_record_bytes("C0", 1, goods="散装水泥（普通包装）"),
            make_record_bytes("C0", 2, goods='精密"轴承"|套件\\A'),
        ])
        recs = parse_all(data)
        self.assertEqual(len(recs), 2)
        self.assertEqual(recs[0].fields["goods"], "散装水泥（普通包装）")
        self.assertEqual(recs[1].fields["goods"], '精密"轴承"|套件\\A')
        self.assertFalse(any(r.malformed for r in recs))

    def test_zero_byte_and_byte_at_a_time(self):
        data = make_stream([
            make_record_bytes("C0", 1),
            make_record_bytes("C0", 2, goods='混"装"|A\\B'),
        ])
        # 全零字节块 + 逐字节
        sizes = [0] * 5 + [1] * (len(data) + 10)
        got, _ = run_incremental(data, sizes)
        base = parse_all(data)
        self.assertEqual([r.fields for r in got], [r.fields for r in base])

    def test_split_inside_escape_quote_and_multibyte(self):
        data = make_stream([
            make_record_bytes("C0", 7, goods='LPG\\罐式|集"装"箱'),
            make_record_bytes("C1", 8, goods="煤炭（动力煤）"),
        ])
        # 在每个字节位置前后切开都要等价
        for cut in range(len(data)):
            parser = IncrementalParser()
            got = parser.feed(data[:cut])
            got += parser.feed(data[cut:])
            got += parser.finish()
            base = parse_all(data)
            self.assertEqual(
                [r.fields for r in got],
                [r.fields for r in base],
                f"在字节 {cut} 切开后序列不一致",
            )

    def test_random_chunk_invariance_on_large_stream(self):
        _, stream, _, _ = build_benchmark_stream(2_000, replay_ratio=0.25, seed=7)
        self._assert_equal_baseline(stream)

    def test_empty_blocks_and_consecutive_separators(self):
        data = b"\x1e\x1e" + make_record_bytes("C0", 1) + b"\x1e\x1e"
        recs = parse_all(data)
        self.assertEqual(len(recs), 1)
        parser = IncrementalParser()
        self.assertEqual(parser.feed(b""), [])
        got = parser.feed(data)
        self.assertEqual(parser.records_empty, 3)
        self.assertEqual(len(got), 1)

    def test_unterminated_quote_is_malformed_but_recovers(self):
        good = make_record_bytes("C0", 2)
        data = 'ch=C0|seq=1|goods="未闭合引号|x=1\x1e'.encode("utf-8") + good + b"\x1e"
        recs = parse_all(data)
        self.assertEqual(len(recs), 2)
        self.assertTrue(recs[0].malformed)
        self.assertFalse(recs[1].malformed)
        self.assertEqual(recs[1].fields["seq"], "2")
        # 任意切分下恢复点同样准确
        self._assert_equal_baseline(data)

    def test_missing_eq_and_trailing_partial(self):
        data = b"ch=C0|garbage|seq=1|cars=4\x1e"
        recs = parse_all(data)
        self.assertEqual(len(recs), 1)
        self.assertTrue(recs[0].malformed)

        # 流末尾残缺记录：finish 跳过、不产出
        parser = IncrementalParser()
        tail = b"ch=C0|seq=9|cars=10"
        self.assertEqual(parser.feed(tail), [])
        self.assertEqual(parser.finish(), [])
        self.assertEqual(parser.incomplete_at_finish, 1)

    def test_raw_bytes_roundtrip(self):
        raw = make_record_bytes("C0", 3, goods='A"B|C\\D中文')
        rec = parse_all(raw + b"\x1e")[0]
        self.assertEqual(rec.raw, raw)


class DeduperTests(unittest.TestCase):
    def _check_sequence(self, impl, sequence):
        seen = {}
        for seq, fp in sequence:
            status, stored = impl.check(seq, fp)
            if seq not in seen:
                self.assertEqual(status, NEW)
                seen[seq] = fp
            elif seen[seq] == fp:
                self.assertEqual(status, DUP)
            else:
                self.assertEqual(status, CONFLICT)
                self.assertEqual(stored, seen[seq])  # 原指纹不被覆盖

    def test_bitmap_and_interval_equivalence(self):
        rng = random.Random(99)
        for window in (4, 8, 16):
            bm = BitmapWindowDeduper(window)
            iv = IntervalDeduper()
            seq_stream = []
            for _ in range(500):
                seq = rng.randint(0, 60)
                fp = 1000 + seq if rng.random() < 0.9 else 999_999
                seq_stream.append((seq, fp))
            self._check_sequence(bm, seq_stream)
            self._check_sequence(iv, seq_stream)
            self.assertEqual(bm.seen_count(), iv.seen_count())

    def test_large_span_replay_goes_to_overflow(self):
        bm = BitmapWindowDeduper(8)
        self.assertEqual(bm.check(0, 11)[0], NEW)
        for s in range(1, 30):
            self.assertEqual(bm.check(s, 100 + s)[0], NEW)
        # 老序号 0 已沉淀进溢出表，同指纹重复
        self.assertEqual(bm.check(0, 11)[0], DUP)
        # 篡改冲突
        status, stored = bm.check(0, 22)
        self.assertEqual(status, CONFLICT)
        self.assertEqual(stored, 11)
        # 原确认指纹仍在
        self.assertEqual(bm.check(0, 11)[0], DUP)

    def test_hole_fill_in_window(self):
        bm = BitmapWindowDeduper(8)
        for s in (0, 1, 5, 9):
            self.assertEqual(bm.check(s, s + 1)[0], NEW)
        for s in (0, 1, 5, 9):
            self.assertEqual(bm.check(s, s + 1)[0], DUP)
        self.assertEqual(bm.check(3, 4)[0], NEW)  # 窗内空洞回填
        self.assertEqual(bm.check(3, 4)[0], DUP)

    def test_snapshot_restore_roundtrip(self):
        bm = BitmapWindowDeduper(8)
        iv = IntervalDeduper()
        for s, fp in [(0, 1), (1, 2), (50, 51), (2, 3)]:
            bm.check(s, fp)
            iv.check(s, fp)
        bm2 = BitmapWindowDeduper.restore(json.loads(json.dumps(bm.snapshot())))
        iv2 = IntervalDeduper.restore(json.loads(json.dumps(iv.snapshot())))
        for s, fp in [(0, 1), (1, 2), (50, 51), (2, 3), (7, 8)]:
            self.assertEqual(bm.check(s, fp)[0], bm2.check(s, fp)[0])
            self.assertEqual(iv.check(s, fp)[0], iv2.check(s, fp)[0])


class ServiceDedupTests(unittest.TestCase):
    def test_replay_dedup_and_conflict_alarm(self):
        unique, stream_all, meta, n_replay = build_benchmark_stream(
            1_000, replay_ratio=0.25
        )
        svc = TelegramService()
        report = svc.feed(stream_all)
        expected_cars = sum(m["cars"] for m in meta)
        self.assertEqual(svc.telegram_count, 1_000)
        self.assertEqual(svc.total_cars, expected_cars)
        self.assertEqual(svc.duplicate_dropped, n_replay)
        self.assertEqual(len(report.accepted), 1_000)

        # 同序号载荷篡改：单独报警，车皮与流水不动
        first = meta[0]
        original_raw = make_record_bytes(first["ch"], first["seq"], cars=first["cars"])
        tampered = make_record_bytes(first["ch"], first["seq"], cars=999)
        before_cars = svc.total_cars
        rep = svc.feed(tampered + b"\x1e")
        self.assertEqual(len(rep.conflicts), 1)
        self.assertEqual(svc.total_cars, before_cars)
        self.assertEqual(svc.telegram_count, 1_000)
        alarm = svc.conflict_alarms[0]
        self.assertEqual(alarm.channel, first["ch"])
        self.assertEqual(alarm.original_fingerprint,
                         fingerprint_of(original_raw))
        self.assertNotEqual(alarm.original_fingerprint, alarm.replay_fingerprint)
        # 原始确认电报仍能被同载荷重播识别为 DUP（被护住）
        rep2 = svc.feed(original_raw + b"\x1e")
        self.assertEqual(rep2.duplicate_dropped, 1)
        self.assertEqual(len(rep2.conflicts), 0)

    def test_interval_backend_matches_bitmap(self):
        _, stream, meta, _ = build_benchmark_stream(1_500, replay_ratio=0.4, seed=3)
        a = TelegramService(deduper_type="bitmap")
        b = TelegramService(deduper_type="interval")
        a.feed(stream)
        b.feed(stream)
        self.assertEqual(a.total_cars, b.total_cars)
        self.assertEqual(a.telegram_count, b.telegram_count)
        self.assertEqual(a.duplicate_dropped, b.duplicate_dropped)
        self.assertEqual(len(a.conflict_alarms), len(b.conflict_alarms))

    def test_restart_resume_with_old_packets(self):
        unique, stream_all, meta, n_replay = build_benchmark_stream(
            800, replay_ratio=0.25
        )
        cut = len(stream_all) // 2
        svc = TelegramService()
        svc.feed(stream_all[:cut])
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "state.json")
            svc.save(path)
            revived = TelegramService.load(path)
            # 续灌：从半截开始的剩余字节 + 整段旧包再灌一遍
            revived.feed(stream_all[cut:])
            after_resume_dups = revived.duplicate_dropped
            revived.feed(stream_all)

        # 续灌完成：流水与车皮与整段直读基线严格吻合
        baseline = TelegramService()
        baseline.feed(stream_all)
        self.assertEqual(revived.telegram_count, baseline.telegram_count)
        self.assertEqual(revived.total_cars, baseline.total_cars)
        self.assertEqual(revived.total_cars, sum(m["cars"] for m in meta))
        # 整段旧包重灌不含任何新报：电报流水不再增长，全部转为重复丢弃
        self.assertEqual(
            revived.duplicate_dropped,
            after_resume_dups + baseline.telegram_count + n_replay,
        )

    def test_malformed_skipped_and_boundary_recovery(self):
        bad = 'ch=C0|seq=1|goods="坏引号|cars=5\x1e'.encode("utf-8")
        good1 = make_record_bytes("C0", 2, cars=7)
        good2 = make_record_bytes("C0", 3, cars=9)
        svc = TelegramService()
        svc.feed(bad + good1 + b"\x1e" + good2 + b"\x1e")
        self.assertEqual(svc.malformed_skipped, 1)
        self.assertEqual(svc.telegram_count, 2)
        self.assertEqual(svc.total_cars, 16)


class LegacyDefectReproTests(unittest.TestCase):
    def test_legacy_splits_quoted_pipe(self):
        # 引号包裹但内含裸竖线：合规解析器视作货名一部分，老解析器无视
        # 引号直接硬劈，goods 字段被截断且多出“套件”残段
        raw = 'ch=C0|seq=1|goods="轴承6205|套件"|cars=4\x1e'.encode("utf-8")
        legacy = legacy_split_records(raw)[0]
        correct = parse_all(raw)[0]
        # 老解析器硬劈：货名在竖线处截断，后半“套件”因无等号被静默丢弃
        self.assertEqual(legacy["goods"], '"轴承6205')
        self.assertNotIn("套件", "".join(legacy.values()))
        self.assertEqual(correct.fields["goods"], "轴承6205|套件")
        self.assertFalse(correct.malformed)

    def test_legacy_last_seq_double_counts(self):
        r1 = make_record_bytes("C0", 1, cars=40)
        r2 = make_record_bytes("C0", 2, cars=50)
        r3 = make_record_bytes("C0", 3, cars=60)
        # 乱序重播：新报之后插回 seq=1 的旧报
        stream = make_stream([r1, r2, r3, r1])
        legacy = LegacyLastSeqDeduper()
        cars, count = legacy.ingest(stream)
        # 老逻辑：seq=1 不是紧邻末号(3)，车皮被重复累加
        self.assertEqual(cars, 40 + 50 + 60 + 40)
        self.assertEqual(count, 4)

        svc = TelegramService()
        svc.feed(stream)
        self.assertEqual(svc.total_cars, 40 + 50 + 60)
        self.assertEqual(svc.telegram_count, 3)
        self.assertEqual(svc.duplicate_dropped, 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
