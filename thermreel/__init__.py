"""thermreel：轨旁质检卷盘的边查样边缩卷库。

公开入口：
  * open(directory) / open_reel(directory)：打开目录下的卡，返回 Reel；
  * Reel.read(slot)：质检查样，(原样, 有符号极差) 或 None；
  * Reel.compact()：就地缩卷，返回 "ok" / "bad" / "unsupported"；
  * CardDevice：底层 69 页卡设备，read 可短读、write 整页写。
"""

from .card import CARD_FILENAME, PAGE_COUNT, PAGE_SIZE, CardDevice, open_device
from .codec import SAMPLE_BYTES, SAMPLE_COUNT, BadFrame
from .reel import (
    BAD,
    OK,
    UNSUPPORTED,
    MODE_COMPACTED,
    MODE_LEGACY,
    Reel,
    open_reel,
)

__all__ = [
    "open",
    "open_reel",
    "Reel",
    "CardDevice",
    "open_device",
    "BadFrame",
    "PAGE_SIZE",
    "PAGE_COUNT",
    "CARD_FILENAME",
    "SAMPLE_BYTES",
    "SAMPLE_COUNT",
    "MODE_LEGACY",
    "MODE_COMPACTED",
    "OK",
    "BAD",
    "UNSUPPORTED",
]


def open(directory):  # noqa: A001 - 题目指定的库入口名
    """打开目录 d 下独占 69 页的卡，返回卷盘句柄。"""
    return open_reel(directory)
