"""页帧格式与字节级编解码。

旧槽页（页 1..64，TR01）::

    偏移 0..3    魔数 b"TR01"
    偏移 4..7    u32 槽号（小端）
    偏移 8..11   4 个零字节
    偏移 12..4091  4080 字节 i16 原样（每点 2 字节，小端，共 2040 点）
    偏移 4092..4095 u32 CRC32（小端，覆盖前面的 4092 字节）

缩卷后：
  * 页 0 为基准页 TRC1，槽 0 的原样以同样方式存放在帧内；
  * 页 65..68 为差量区 TRD1，逐页自描述（魔数 + 长度 + CRC）。

短页、头错或 CRC 错一律视为坏槽/坏帧。
"""

import struct
import zlib

from .card import PAGE_SIZE

SAMPLE_BYTES = 4080
SAMPLE_COUNT = SAMPLE_BYTES // 2  # 2040
FRAME_BODY = PAGE_SIZE - 4        # CRC 之前的 4092 字节

LEGACY_MAGIC = b"TR01"
BASE_MAGIC = b"TRC1"
DELTA_MAGIC = b"TRD1"

LEGACY_PAGE_FOR_SLOT = 1          # 槽 i 位于页 i+1
BASE_PAGE = 0
DELTA_FIRST_PAGE = 65
DELTA_PAGE_COUNT = 4
SLOT_COUNT = 64

# 差量区每页净荷头部：u16 帧内槽数 + 每槽 (u8 相对页号, u16 帧内偏移)
JUMP_ENTRY_COUNT = SLOT_COUNT - 1  # 槽 1..63
JUMP_HEADER_SIZE = 2 + 3 * JUMP_ENTRY_COUNT  # = 191

# 单条差量记录：u16 点号 + i8 有符号差值
RECORD_SIZE = 3
MAX_RECORDS_PER_SLOT = 16          # 备料约定每槽仅翻 16 个点


class BadFrame(Exception):
    """帧不可用：短页、头错或 CRC 错。"""


def _check_crc(page_bytes, magic):
    if len(page_bytes) != PAGE_SIZE:
        raise BadFrame("short page")
    if page_bytes[:4] != magic:
        raise BadFrame("bad magic")
    (crc,) = struct.unpack_from("<I", page_bytes, PAGE_SIZE - 4)
    if zlib.crc32(page_bytes[:FRAME_BODY]) & 0xFFFFFFFF != crc:
        raise BadFrame("crc mismatch")


def build_legacy_frame(slot, raw):
    """组装一个 TR01 旧槽页。"""
    if len(raw) != SAMPLE_BYTES:
        raise ValueError("raw must be exactly 4080 bytes")
    body = bytearray(FRAME_BODY)
    body[0:4] = LEGACY_MAGIC
    struct.pack_into("<I", body, 4, slot)
    # body[8:12] 保持为四个零字节
    body[12:12 + SAMPLE_BYTES] = raw
    frame = bytes(body)
    return frame + struct.pack("<I", zlib.crc32(frame) & 0xFFFFFFFF)


def parse_legacy_frame(page_bytes, expected_slot):
    """校验并解析 TR01 页，返回 4080 字节原样；失败抛 BadFrame。"""
    _check_crc(page_bytes, LEGACY_MAGIC)
    (slot,) = struct.unpack_from("<I", page_bytes, 4)
    reserved = page_bytes[8:12]
    if slot != expected_slot or reserved != b"\x00\x00\x00\x00":
        raise BadFrame("header fields mismatch")
    return bytes(page_bytes[12:12 + SAMPLE_BYTES])


def build_base_frame(raw):
    """组装页 0 的 TRC1 基准页（槽 0 原样）。"""
    if len(raw) != SAMPLE_BYTES:
        raise ValueError("raw must be exactly 4080 bytes")
    body = bytearray(FRAME_BODY)
    body[0:4] = BASE_MAGIC
    struct.pack_into("<I", body, 4, 0)
    body[12:12 + SAMPLE_BYTES] = raw
    frame = bytes(body)
    return frame + struct.pack("<I", zlib.crc32(frame) & 0xFFFFFFFF)


def parse_base_frame(page_bytes):
    """校验并解析页 0 TRC1，返回槽 0 原样；非 TRC1/坏帧抛 BadFrame。"""
    _check_crc(page_bytes, BASE_MAGIC)
    (slot,) = struct.unpack_from("<I", page_bytes, 4)
    if slot != 0:
        raise BadFrame("base frame slot must be 0")
    return bytes(page_bytes[12:12 + SAMPLE_BYTES])


def signed_range(raw):
    """返回 (最小值, 最大值)；i16 小端，有符号。"""
    lo = 32767
    hi = -32768
    for v in memoryview(raw).cast("h"):
        if v < lo:
            lo = v
        if v > hi:
            hi = v
    return lo, hi


def build_delta_records(base_raw, slot_raw):
    """把一个槽相对槽 0 的差异压成记录：(点号, 有符号差值)。

    两点差超过 i8 范围时返回 None，表示该卡无法缩卷（unsupported）。
    """
    base = memoryview(base_raw).cast("h")
    cur = memoryview(slot_raw).cast("h")
    records = bytearray()
    for idx in range(SAMPLE_COUNT):
        diff = cur[idx] - base[idx]
        if diff == 0:
            continue
        if diff < -128 or diff > 127:
            return None
        records += struct.pack("<hB", idx, diff & 0xFF)
    return bytes(records)


def pack_delta_pages(blob):
    """把差量净荷（含跳转表）切成最多 4 个 TRD1 页帧。"""
    frames = []
    payload_capacity = FRAME_BODY - 8  # 每页：magic4 + length4 + payload + crc4
    offset = 0
    if len(blob) == 0:
        blob = b""
    while offset < len(blob) or not frames:
        chunk = blob[offset:offset + payload_capacity]
        body = bytearray(FRAME_BODY)
        body[0:4] = DELTA_MAGIC
        struct.pack_into("<I", body, 4, len(chunk))
        body[8:8 + len(chunk)] = chunk
        frame = bytes(body)
        frames.append(frame + struct.pack("<I", zlib.crc32(frame) & 0xFFFFFFFF))
        offset += payload_capacity
        if len(frames) > DELTA_PAGE_COUNT:
            raise ValueError("delta area overflow")
    return frames


def parse_delta_page(page_bytes):
    """校验 TRD1 页并返回其净荷字节；坏帧抛 BadFrame。"""
    _check_crc(page_bytes, DELTA_MAGIC)
    (length,) = struct.unpack_from("<I", page_bytes, 4)
    capacity = FRAME_BODY - 8
    if length > capacity:
        raise BadFrame("delta payload length out of range")
    return bytes(page_bytes[8:8 + length])


def build_jump(records_bytes_per_slot):
    """构造差量区首页净荷：跳转表 + 紧接其后的记录流。

    records_bytes_per_slot: 长度 63 的列表，元素为槽 1..63 的记录字节
    （记录不跨页；若单槽记录在当前页放不下则整体推到下一页开头）。
    返回 (blob, locations)，locations[i] = (相对页号, 帧内净荷偏移)。
    """
    payload_capacity = FRAME_BODY - 8
    header = bytearray(JUMP_HEADER_SIZE)
    struct.pack_into("<H", header, 0, SLOT_COUNT)

    cursor = JUMP_HEADER_SIZE          # 逻辑净荷流中的位置
    page_breaks = [0]                  # 每页起始的逻辑偏移
    locations = []
    record_stream = bytearray()

    for rec in records_bytes_per_slot:
        size = len(rec)
        page_index = len(page_breaks) - 1
        page_start = page_breaks[page_index]
        in_page = cursor - page_start
        if size and in_page + size > payload_capacity:
            # 换页：用填充对齐到下一页边界
            pad = payload_capacity - in_page
            record_stream += b"\x00" * pad
            cursor += pad
            page_index += 1
            page_breaks.append(cursor)
            in_page = 0
        locations.append((page_index, in_page))
        if size:
            record_stream += rec
            cursor += size

    for i, (rel_page, in_page_offset) in enumerate(locations):
        pos = 2 + 3 * i
        header[pos] = rel_page
        struct.pack_into("<H", header, pos + 1, in_page_offset)

    return bytes(header) + bytes(record_stream), locations


def read_jump(blob0):
    """从差量区首页净荷读出跳转表：返回 {槽号: (相对页号, 帧内偏移)}。"""
    if len(blob0) < JUMP_HEADER_SIZE:
        raise BadFrame("delta jump table truncated")
    (count,) = struct.unpack_from("<H", blob0, 0)
    if count != SLOT_COUNT:
        raise BadFrame("delta jump table slot count mismatch")
    table = {}
    for i in range(JUMP_ENTRY_COUNT):
        pos = 2 + 3 * i
        rel_page = blob0[pos]
        (in_page_offset,) = struct.unpack_from("<H", blob0, pos + 1)
        table[i + 1] = (rel_page, in_page_offset)
    return table


def apply_delta(base_raw, records):
    """按记录在槽 0 原样上重建某槽的原样字节。"""
    out = bytearray(base_raw)
    view = memoryview(out).cast("h")
    pos = 0
    while pos + RECORD_SIZE <= len(records):
        (idx, diff_byte) = struct.unpack_from("<hB", records, pos)
        diff = struct.unpack("<b", bytes((diff_byte,)))[0]
        if not 0 <= idx < SAMPLE_COUNT:
            raise BadFrame("delta record index out of range")
        value = int(view[idx]) + diff
        if value < -32768 or value > 32767:
            raise BadFrame("delta reconstruct out of i16")
        view[idx] = value
        pos += RECORD_SIZE
    if pos != len(records):
        raise BadFrame("delta record stream truncated")
    return bytes(out)
