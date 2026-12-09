"""热缩卷盘：旧槽质检读取与就地缩卷。

两种形态：
  * 旧卡（legacy）：页 0 全零，槽 0..63 依次在页 1..64 的 TR01 帧内；
  * 缩卷卡（compacted）：页 0 为 TRC1 基准（槽 0 原样），页 65..68 为
    TRD1 差量区，冷开后的查询只触碰这些页，绝不回读旧槽页。

结果语义（compact() 返回值）：
  * "bad"         扫描遇到坏槽，零写；
  * "unsupported" 整卡完整但某槽存在与槽 0 相差超过 16 点的采样，零写；
  * "ok"          缩卷成功；对同一实例或冷开重办均零写再返 "ok"。
"""

import os
import threading

from . import codec
from .card import (
    CARD_FILENAME,
    CardDevice,
    PAGE_COUNT,
    PAGE_SIZE,
)

MODE_LEGACY = "legacy"
MODE_COMPACTED = "compacted"

OK = "ok"
BAD = "bad"
UNSUPPORTED = "unsupported"

_MAX_ABS_DELTA = 16


class Reel:
    """独占一张卡的卷盘句柄。"""

    def __init__(self, device):
        if not isinstance(device, CardDevice):
            raise TypeError("Reel requires a CardDevice")
        self._d = device
        self._lock = threading.RLock()          # 保护形态切换
        self._cond = threading.Condition(self._lock)
        self._compact_lock = threading.Lock()   # 同时只允许一次缩卷
        self._legacy_readers = 0
        self._mode = None
        self._base_raw = None                   # 槽 0 原样（缩卷后常驻）
        self._jump = None                       # {槽: (相对页, 帧内偏移)}
        self._delta_cache = {}                  # 相对页 -> 净荷字节
        self._jump_loaded = False
        self.read_gate = None                   # read(i) 取页前钩子
        self.pre_write_gate = None              # compact 首次写预留页前钩子
        self._open()

    # ------------------------------------------------------------------ 开卡
    def _open(self):
        """冷开识别形态；开卡自身的页读不计入查询预算。"""
        page0 = self._d.read(0)
        if len(page0) == PAGE_SIZE and page0[:4] == codec.BASE_MAGIC:
            try:
                self._base_raw = codec.parse_base_frame(page0)
            except codec.BadFrame:
                self._mode = MODE_LEGACY
            else:
                self._mode = MODE_COMPACTED
        else:
            # 全零的全新卡、旧卡、或无法识别的页 0：按旧卡处理
            self._mode = MODE_LEGACY

    # ------------------------------------------------------------- 委托页 IO
    @property
    def device(self):
        return self._d

    def read_page(self, page):
        return self._d.read(page)

    def write_page(self, page, data):
        self._d.write(page, data)

    # 允许把 Reel 当作题目中的 d 使用：页级 read/write 别名
    def read(self, slot):
        """质检查样：返回 (原样 4080B, 有符号极差) 或 None（坏槽）。"""
        return self._read_slot(slot)

    def write(self, page, data):
        """整页写，直接委托给卡设备。"""
        self._d.write(page, data)

    def close(self):
        with self._lock:
            self._d.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()

    # ------------------------------------------------------------------ 查样
    def _check_slot(self, slot):
        if isinstance(slot, bool) or not isinstance(slot, int):
            raise ValueError("slot must be an integer")
        if not 0 <= slot < codec.SLOT_COUNT:
            raise ValueError(f"slot out of range: {slot}")

    def _read_slot(self, slot):
        self._check_slot(slot)

        with self._cond:
            if self.read_gate is not None:
                # 题目钩子：旧读在取页前暂停；暂停期间可被缩卷先行
                self.read_gate(slot, self._mode)
            if self._mode == MODE_COMPACTED:
                return self._read_compacted_locked(slot)
            # 登记为旧读：缩卷首写预留页前必须等我们结束
            self._legacy_readers += 1
            legacy_mode = True

        try:
            page = codec.LEGACY_PAGE_FOR_SLOT + slot
            page_bytes = self._d.read(page)     # 取页动作在锁外
        finally:
            if legacy_mode:
                with self._cond:
                    self._legacy_readers -= 1
                    if self._legacy_readers == 0:
                        self._cond.notify_all()

        with self._cond:
            if self._mode == MODE_COMPACTED:
                # 取页期间卡已缩成：即使页号相同、CRC 正确，也必须交原样
                return self._read_compacted_locked(slot)

        try:
            raw = codec.parse_legacy_frame(page_bytes, slot)
        except codec.BadFrame:
            return None
        lo, hi = codec.signed_range(raw)
        return raw, hi - lo

    def _read_compacted_locked(self, slot):
        """缩卷形态读取；只触碰页 0（已缓存）与页 65..68。"""
        if slot == 0:
            raw = self._base_raw
        else:
            if not self._jump_loaded:
                blob0 = self._fetch_delta_payload_locked(0)
                self._jump = codec.read_jump(blob0)
                self._jump_loaded = True
            rel_page, in_page_offset = self._jump[slot]
            blob = self._fetch_delta_payload_locked(rel_page)
            records = self._extract_records_locked(blob, in_page_offset, slot)
            raw = codec.apply_delta(self._base_raw, records)
        lo, hi = codec.signed_range(raw)
        return raw, hi - lo

    def _fetch_delta_payload_locked(self, rel_page):
        if rel_page < 0 or rel_page >= codec.DELTA_PAGE_COUNT:
            raise codec.BadFrame("delta page reference out of range")
        cached = self._delta_cache.get(rel_page)
        if cached is not None:
            return cached
        page = codec.DELTA_FIRST_PAGE + rel_page
        payload = codec.parse_delta_page(self._d.read(page))
        self._delta_cache[rel_page] = payload
        return payload

    def _extract_records_locked(self, blob, offset, slot):
        """按定长 3 字节记录切出本槽记录流（下一跳转项即边界）。"""
        end = len(blob)
        # 优先用同一页内下一个槽的起点做边界
        for other, (other_page, other_off) in self._jump.items():
            if other_page == self._jump[slot][0] and other_off > offset:
                end = min(end, other_off)
        chunk = blob[offset:end]
        # 记录为 3 字节定长，尾部可能有换页填充零
        usable = (len(chunk) // codec.RECORD_SIZE) * codec.RECORD_SIZE
        return chunk[:usable]

    # ------------------------------------------------------------------ 缩卷
    def compact(self):
        with self._compact_lock:
            with self._cond:
                # 重办或并发排队者进入时卡已缩成：ok 且零写
                if self._mode == MODE_COMPACTED:
                    return OK

            # ---- 第一阶段：流式扫描旧槽，全部为页读，不做任何写 ----------
            # 内存预算内只保留槽 0 原样（4080B）与每槽差量记录（<=48B/槽），
            # 每个旧槽页读完即算即弃，绝不囤积 64 份原样。
            page0_bytes = self._d.read(codec.LEGACY_PAGE_FOR_SLOT)
            try:
                base_raw = codec.parse_legacy_frame(page0_bytes, 0)
            except codec.BadFrame:
                return BAD
            base_view = memoryview(base_raw).cast("h")

            record_blobs = []
            for slot in range(1, codec.SLOT_COUNT):
                page = codec.LEGACY_PAGE_FOR_SLOT + slot
                page_bytes = self._d.read(page)
                try:
                    raw = codec.parse_legacy_frame(page_bytes, slot)
                except codec.BadFrame:
                    return BAD                      # 坏槽：零写
                cur_view = memoryview(raw).cast("h")
                for idx in range(codec.SAMPLE_COUNT):
                    if abs(cur_view[idx] - base_view[idx]) > _MAX_ABS_DELTA:
                        return UNSUPPORTED          # 超 16 点：零写
                records = codec.build_delta_records(base_raw, raw)
                if records is None:
                    return UNSUPPORTED
                record_blobs.append(records)

            blob, _locations = codec.build_jump(record_blobs)
            del record_blobs                        # 跳转 blob 已含全部记录
            delta_frames = codec.pack_delta_pages(blob)
            base_frame = codec.build_base_frame(base_raw)

            # ---- 第二阶段：首写预留页前，等所有在飞旧读结束 --------------
            with self._cond:
                if self.pre_write_gate is not None:
                    self.pre_write_gate()
                while self._legacy_readers:
                    self._cond.wait()

                writes = []
                for i, frame in enumerate(delta_frames):
                    writes.append((codec.DELTA_FIRST_PAGE + i, frame))
                writes.append((codec.BASE_PAGE, base_frame))  # 页 0 最后提交
                for page, frame in writes:
                    self._d.write(page, frame)

                self._mode = MODE_COMPACTED
                self._base_raw = base_raw
                self._delta_cache = {}
                self._jump_loaded = False
                self._cond.notify_all()
            return OK


def open_reel(directory):
    """打开目录下的卡（独占 69 页），返回 Reel。"""
    path = os.path.join(os.fspath(directory), CARD_FILENAME)
    device = CardDevice(path, create=True)
    return Reel(device)
