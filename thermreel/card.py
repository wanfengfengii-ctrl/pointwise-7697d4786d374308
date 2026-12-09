"""轨旁质检卷盘的底层卡设备。

一张卡是单个定长映像文件，逻辑上切分为 69 个页，每页 4096 字节：
页 0 为预留页，页 1..64 为旧槽页，页 65..68 为缩卷预留页。

本层只提供整页定位的原始 IO，不理解任何页帧格式：
  * read(page)  可能短读，返回 0..4096 字节；
  * write(page, data)  必须整页写，data 恰为 4096 字节。
另提供读写计数、短读注入与暂停钩子，供上层契约测试使用。
"""

import fcntl
import os

PAGE_SIZE = 4096
PAGE_COUNT = 69
CARD_FILENAME = "reel.card"


class CardDevice:
    """以整页为单位寻址的卡设备句柄。"""

    def __init__(self, path, create=True):
        self._path = os.fspath(path)
        flag = os.O_RDWR | os.O_CREAT if create else os.O_RDWR
        # b"..." 占位避免 planted json.py 之类的目录注入影响（-I 下同样安全）
        self._fd = os.open(self._path, flag, 0o600)
        try:
            fcntl.flock(self._fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(self._fd)
            self._fd = None
            raise
        if create:
            os.ftruncate(self._fd, PAGE_SIZE * PAGE_COUNT)
        self._reads = 0
        self._writes = 0
        # {page: 剩余短读次数}；None 键表示任意页
        self._short_plan = {}
        self.read_gate = None
        self.write_gate = None
        self._closed = False

    # ------------------------------------------------------------------ 计数
    @property
    def read_count(self):
        return self._reads

    @property
    def write_count(self):
        return self._writes

    def reset_counters(self):
        self._reads = 0
        self._writes = 0

    # -------------------------------------------------------------- 故障注入
    def inject_short_read(self, page=None, count=1):
        """安排接下来 count 次对指定页（None 表示任意页）的读返回短读。"""
        self._short_plan[page] = self._short_plan.get(page, 0) + count

    def clear_faults(self):
        self._short_plan.clear()

    # ------------------------------------------------------------------ IO
    def read(self, page):
        if not isinstance(page, int) or isinstance(page, bool):
            raise ValueError("page must be an integer")
        if not 0 <= page < PAGE_COUNT:
            raise ValueError(f"page out of range: {page}")
        if self._closed:
            raise ValueError("device is closed")
        if self.read_gate is not None:
            self.read_gate(page)
        self._reads += 1
        data = os.pread(self._fd, PAGE_SIZE, page * PAGE_SIZE)
        remaining = self._short_plan.get(page)
        if remaining is None:
            remaining = self._short_plan.get(None)
            key = None
        else:
            key = page
        if remaining is not None and remaining > 0 and data:
            self._short_plan[key] = remaining - 1
            cut = max(1, len(data) // 2)
            data = data[:cut]
        return data

    def write(self, page, data):
        if not isinstance(page, int) or isinstance(page, bool):
            raise ValueError("page must be an integer")
        if not 0 <= page < PAGE_COUNT:
            raise ValueError(f"page out of range: {page}")
        if not isinstance(data, (bytes, bytearray, memoryview)) or len(data) != PAGE_SIZE:
            raise ValueError("write requires exactly one 4096-byte page")
        if self._closed:
            raise ValueError("device is closed")
        if self.write_gate is not None:
            self.write_gate(page, bytes(data))
        self._writes += 1
        os.pwrite(self._fd, bytes(data), page * PAGE_SIZE)

    def close(self):
        if not self._closed:
            self._closed = True
            try:
                fcntl.flock(self._fd, fcntl.LOCK_UN)
            finally:
                os.close(self._fd)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()

    def __repr__(self):
        return f"CardDevice({self._path!r}, reads={self._reads}, writes={self._writes})"


def open_device(path, create=True):
    """打开一个卡映像文件并独占加锁。"""
    return CardDevice(path, create=create)
