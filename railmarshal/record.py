"""调车电报的自定义记录格式（线上线路格式）。

一条电报是一条记录，记录之间以 ASCII RS(0x1e) 分隔；记录内部以竖线
``|`` 分隔字段，字段以等号 ``=`` 分隔键与值。值可整体用双引号包裹，
引号内允许出现被反斜杠转义的 ``"``、``|``、``=``、``\\`` 以及中文字符；
转义只在引号值内生效。本模块同时给出按字节处理的转义/反转义工具，
逐字节处理天然不会切断 UTF-8 多字节字符。
"""

from __future__ import annotations

RS = 0x1E          # record separator：电报之间的自定义记录符
PIPE = 0x7C        # |
EQ = 0x3D          # =
QUOTE = 0x22       # "
BACKSLASH = 0x5C   # 反斜杠

ESCAPABLE = frozenset(b'"|=\\')

# 业务字段名
F_CHAN = "ch"        # 频道（信道）
F_SEQ = "seq"        # 该频道内的逻辑序号
F_TRAIN = "train"    # 车次
F_CARS = "cars"      # 车皮数
F_GOODS = "goods"    # 品名（可能含转义引号、竖线、中文）
F_BRAKE = "brake"    # 制动检查结论 ok / fault
F_VER = "ver"        # 车况流水版本号

REQUIRED_FIELDS = (F_CHAN, F_SEQ, F_TRAIN, F_CARS)


def escape_value(text: str) -> str:
    """把一个原始字符串编码为可放进引号值的转义文本（不包外层引号）。"""
    out = []
    for ch in text:
        if ch in ('"', '|', '=', '\\'):
            out.append('\\')
        out.append(ch)
    return ''.join(out)


def encode_record(fields: dict) -> bytes:
    """把键值字典编码为线上字节（不含结尾记录符）。"""
    parts = []
    for key, value in fields.items():
        text = str(value)
        if any(c in text for c in ('"', '|', '=', '\\', '\x1e')):
            text = '"' + escape_value(text) + '"'
        parts.append(f"{key}={text}")
    return ('|'.join(parts)).encode("utf-8")


def unescape(raw: bytes) -> bytes:
    """反转义引号内的值：``\\x`` -> ``x``（x 为引号/竖线/等号/反斜杠）。

    对未识别的转义保留反斜杠原样，保证字节级可逆、无信息丢失。
    """
    if BACKSLASH not in raw:
        return raw
    out = bytearray()
    i = 0
    n = len(raw)
    while i < n:
        b = raw[i]
        if b == BACKSLASH and i + 1 < n and raw[i + 1] in ESCAPABLE:
            out.append(raw[i + 1])
            i += 2
        else:
            out.append(b)
            i += 1
    return bytes(out)
