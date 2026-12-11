"""测试与基准共用的电报构造工具。"""

import os
import random

from railmarshal.record import encode_record

GOODS_POOL = [
    '精密"轴承"6205|套件\\A',      # 转义引号 + 竖线 + 反斜杠
    "散装水泥（普通包装）",        # 中文
    'LPG\\罐式|集装箱"危规3类"',
    "冷轧钢板/卷板",
    '混装"杂货"|托盘\\2024',
    "煤炭（动力煤，发热量5500）",
    '汽车零部件|含"安全气囊"\\批次7',
]


def make_record_bytes(
    chan: str,
    seq: int,
    *,
    cars: int | None = None,
    train: str | None = None,
    goods: str | None = None,
    brake: str = "ok",
    ver: int | None = None,
) -> bytes:
    fields = {
        "ch": chan,
        "seq": seq,
        "train": train or f"T{chan}-{seq:06d}",
        "cars": cars if cars is not None else (seq % 37) + 3,
        "goods": goods if goods is not None else GOODS_POOL[seq % len(GOODS_POOL)],
        "brake": brake,
    }
    if ver is not None:
        fields["ver"] = ver
    return encode_record(fields)


def make_stream(records: list[bytes], *, rs: bytes = b"\x1e") -> bytes:
    return rs.join(records) + rs


def chunked(data: bytes, sizes):
    """按给定块大小序列切流，允许 0 长度块。"""
    pos = 0
    for size in sizes:
        yield data[pos:pos + size]
        pos += size
    if pos < len(data):
        yield data[pos:]


def random_chunk_sizes(rng: random.Random, n: int, max_size: int = 64):
    sizes = []
    total = 0
    while total < n:
        size = rng.choice([0, 1, 1, 2, 3, 5, 8, 13, 31, max_size])
        sizes.append(size)
        total += size
    return sizes


def gen_unique_telegrams(n: int, channels: int = 4, seed: int = 20261211):
    """生成 n 条互不重复的电报（每频道序号唯一），返回字节与元信息。"""
    rng = random.Random(seed)
    records, meta = [], []
    per_ch = [0] * channels
    for i in range(n):
        ch = f"C{rng.randrange(channels)}"
        seq = per_ch[int(ch[1:])]
        per_ch[int(ch[1:])] += 1
        cars = rng.randint(3, 60)
        raw = make_record_bytes(
            ch, seq, cars=cars, brake="fault" if rng.random() < 0.1 else "ok"
        )
        records.append(raw)
        meta.append({"ch": ch, "seq": seq, "cars": cars})
    return records, meta


def build_benchmark_stream(n_unique: int = 35_000, replay_ratio: float = 0.25,
                           seed: int = 20261211):
    """独立电报 + 乱序重播（重播载荷保持不变）。"""
    rng = random.Random(seed)
    records, meta = gen_unique_telegrams(n_unique, seed=seed)
    n_replay = int(n_unique * replay_ratio)
    replay_idx = rng.sample(range(n_unique), n_replay)
    rng.shuffle(replay_idx)
    replays = [records[i] for i in replay_idx]
    stream_unique = make_stream(records)
    stream_all = make_stream(records + replays)
    return stream_unique, stream_all, meta, n_replay
