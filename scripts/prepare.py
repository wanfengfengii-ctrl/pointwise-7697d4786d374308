"""备料：按题目约定生成测试用卡。

槽 0：Random(9173).randbytes(4080)，前两个 i16 点强制置为 -32768、32767
（有符号极差 65535）；其余槽在槽 0 基础上各翻 16 个不同点的最低位。
所有卡先在堆上造好原样，再通过 thermreel 的整页 IO 落盘。
"""

import os
import random
import shutil
import struct
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from thermreel import CardDevice, codec  # noqa: E402
from thermreel.card import CARD_FILENAME  # noqa: E402

SEED = 9173
FLIP_POINTS = 16
CARDS_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "cards")

GOOD = "good"
BAD = "bad"
UNSUPPORTED = "unsupported"


def build_slot_raws():
    """返回 64 个槽的原样字节（列表），完全确定性。"""
    base = bytearray(random.Random(SEED).randbytes(codec.SAMPLE_BYTES))
    struct.pack_into("<hh", base, 0, -32768, 32767)
    raws = [bytes(base)]
    for slot in range(1, codec.SLOT_COUNT):
        cur = bytearray(base)
        rng = random.Random(SEED + slot)
        indices = rng.sample(range(codec.SAMPLE_COUNT), FLIP_POINTS)
        for idx in indices:
            pos = idx * 2  # 小端 i16 的低位字节在前，翻最低位
            cur[pos] ^= 1
        raws.append(bytes(cur))
    return raws


def _fresh_dir(path):
    if os.path.exists(path):
        shutil.rmtree(path)
    os.makedirs(path)


def write_legacy_card(directory, raws):
    device = CardDevice(os.path.join(directory, CARD_FILENAME), create=True)
    try:
        for slot, raw in enumerate(raws):
            device.write(codec.LEGACY_PAGE_FOR_SLOT + slot,
                         codec.build_legacy_frame(slot, raw))
    finally:
        device.close()


def build_good_card(directory):
    _fresh_dir(directory)
    raws = build_slot_raws()
    write_legacy_card(directory, raws)
    return raws


def build_bad_card(directory, raws, bad_slot=11):
    """在好卡基础上破坏一个槽页的字节，使 CRC 失配。"""
    _fresh_dir(directory)
    write_legacy_card(directory, raws)
    device = CardDevice(os.path.join(directory, CARD_FILENAME), create=False)
    try:
        page_no = codec.LEGACY_PAGE_FOR_SLOT + bad_slot
        frame = bytearray(device.read(page_no))
        frame[100] ^= 0xFF  # 改净荷不改 CRC 尾，必然校验失败
        device.write(page_no, bytes(frame))
    finally:
        device.close()
    return bad_slot


def build_unsupported_card(directory, raws, wild_slot=63, wild_index=7, jump=20):
    """整卡完整，但某槽一个点与槽 0 相差超过 16 点。"""
    _fresh_dir(directory)
    raws = [bytes(r) for r in raws]
    wild = bytearray(raws[wild_slot])
    view = memoryview(wild).cast("h")
    (base_val,) = struct.unpack_from("<h", raws[0], wild_index * 2)
    view[wild_index] = base_val + jump  # 差值 20，超过 16
    raws[wild_slot] = bytes(wild)
    write_legacy_card(directory, raws)
    return wild_slot, wild_index


def main():
    raws = build_good_card(os.path.join(CARDS_DIR, GOOD))
    bad_slot = build_bad_card(os.path.join(CARDS_DIR, BAD), raws)
    wild_slot, wild_index = build_unsupported_card(
        os.path.join(CARDS_DIR, UNSUPPORTED), raws)
    print(f"setup ok: cards under {CARDS_DIR}")
    print(f"  good={GOOD}  bad_slot={bad_slot}  wild_slot={wild_slot}@{wild_index}")


if __name__ == "__main__":
    main()
