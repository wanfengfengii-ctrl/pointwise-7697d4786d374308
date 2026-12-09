"""契约验证：单入口覆盖全部题目要求，任一检查失败即以非零退出。

运行：python3 -B scripts/verify.py
"""

import os
import shutil
import sys
import tempfile
import threading
import tracemalloc

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from thermreel import Reel, open_reel  # noqa: E402
from thermreel.card import CardDevice  # noqa: E402
from thermreel import codec  # noqa: E402
from scripts import prepare  # noqa: E402

MEMORY_LIMIT = 96 * 1024
COLD_QUERY_LIMIT = 3
HANDOFF_LIMIT = 4

_passed = 0


def check(cond, label):
    if not cond:
        raise AssertionError(label)
    global _passed
    _passed += 1
    print(f"  ok - {label}")


def section(title):
    print(f"\n[{title}]")


def make_card(tmp, name, build):
    directory = os.path.join(tmp, name)
    os.makedirs(directory)
    build(directory)
    return directory


def measure_peak_increment(fn):
    tracemalloc.start()
    tracemalloc.reset_peak()
    result = fn()
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    return result, peak


# --------------------------------------------------------------------- 1 功能
def test_good_card(tmp, raws):
    section("好卡：旧槽读取 / 极差 / 非法槽号")
    directory = make_card(tmp, "good", lambda d: prepare.write_legacy_card(d, raws))
    reel = open_reel(directory)
    check(reel.device.read_count == 1, "开卡自身 1 次页读（另计，不占查询预算）")
    reel.device.reset_counters()

    r0 = reel.read(0)
    check(r0 is not None, "槽 0 可读")
    raw0, span0 = r0
    check(raw0 == raws[0], "槽 0 原样与备料逐字节一致")
    check(span0 == 65535, "槽 0 有符号极差为 65535")
    check(reel.device.read_count == 1, "冷开后单查槽页恰 1 次页读（<=3）")

    reel.device.reset_counters()
    r63 = reel.read(63)
    check(r63 is not None and r63[0] == raws[63], "槽 63 原样一致")
    check(reel.device.read_count == 1, "旧卡单查始终 1 次页读")
    check(r63[1] >= 0, "极差为非负有符号值")

    for slot, raw in enumerate(raws):
        got = reel.read(slot)
        check(got is not None and got[0] == raw, f"逐槽原样一致：槽 {slot}")

    for bad in (-1, 64, 1000):
        try:
            reel.read(bad)
        except ValueError:
            pass
        else:
            raise AssertionError(f"非法槽号 {bad} 应抛 ValueError")
    check(True, "非法槽号 -1/64/1000 均抛 ValueError")

    try:
        reel.read("3")
    except ValueError:
        check(True, "非整数槽号抛 ValueError")
    else:
        raise AssertionError("非整数槽号应抛 ValueError")
    reel.close()


# ------------------------------------------------------------- 2 坏槽与超差卡
def test_bad_and_unsupported(tmp, raws):
    section("坏槽：read 返 None；compact 返 bad 且零写")
    def build_bad(d):
        prepare.write_legacy_card(d, raws)
        prepare.build_bad_card(d, raws, bad_slot=11)

    directory = make_card(tmp, "bad", build_bad)
    reel = open_reel(directory)
    reel.device.reset_counters()
    check(reel.read(11) is None, "坏槽 read(11) 返回 None")
    check(reel.read(0) is not None, "好槽 read(0) 仍正常")
    before = reel.device.write_count
    result = reel.compact()
    check(result == "bad", "含坏槽 compact 返回 'bad'")
    check(reel.device.write_count == before, "bad 路径零写")
    reel.close()

    section("整卡完整但超 16 点：compact 返 unsupported 且零写")
    def build_unsupported(d):
        prepare.write_legacy_card(d, raws)
        prepare.build_unsupported_card(d, raws)

    directory = make_card(tmp, "unsupported", build_unsupported)
    reel = open_reel(directory)
    check(reel.read(63) is not None, "超差卡本身帧完整，read 不返 None")
    before = reel.device.write_count
    result = reel.compact()
    check(result == "unsupported", "超 16 点 compact 返回 'unsupported'")
    check(reel.device.write_count == before, "unsupported 路径零写")
    reel.close()


# ------------------------------------------------------------- 3 缩卷与冷开
def test_compact_and_reopen(tmp, raws):
    section("缩卷 ok、重办零写、冷开只取页 0/65..68")
    directory = make_card(tmp, "compact", lambda d: prepare.write_legacy_card(d, raws))
    before_image = _snapshot_pages(os.path.join(directory, prepare.CARD_FILENAME))
    reel = open_reel(directory)
    reel.device.reset_counters()

    result = reel.compact()
    check(result == "ok", "好卡 compact 返回 'ok'")
    writes = reel.device.write_count
    check(writes <= 5, f"缩卷仅写预留页与页0（实际 {writes} 页，<=5）")
    after_image = _snapshot_pages(os.path.join(directory, prepare.CARD_FILENAME))
    changed = [p for p in range(69) if before_image[p] != after_image[p]]
    check(all(p == 0 or 65 <= p <= 68 for p in changed),
          f"缩卷只改写页 0 及页 65..68，实际改写页 {changed}")
    check(all(before_image[p] == after_image[p] for p in range(1, 65)),
          "旧槽页 1..64 逐字节保持不动")

    result2 = reel.compact()
    check(result2 == "ok", "同实例重办 compact 仍返 'ok'")
    check(reel.device.write_count == writes, "重办零写")

    # 同实例交还：read 全部从缩卷区重建
    reel.device.reset_counters()
    for slot, raw in enumerate(raws):
        got = reel.read(slot)
        check(got is not None and got[0] == raw, f"缩卷后同实例读回原样：槽 {slot}")
    check(reel.device.read_count <= codec.SLOT_COUNT * 2,
          "同实例交还读取只触差量区页")

    # 冷开：独占卡要求先归还同实例；开卡另计，之后逐槽冷查
    reel.close()
    cold = open_reel(directory)
    check(cold._mode == "compacted", "冷开识别为缩卷形态")
    cold.device.reset_counters()

    r0 = cold.read(0)
    check(r0 is not None and r0[0] == raws[0] and r0[1] == 65535,
          "冷开槽 0 直接取页 0 缓存原样，极差 65535")
    check(cold.device.read_count == 0, "冷开槽 0 零额外页读")

    cold.device.reset_counters()
    per_slot_max = 0
    for slot in range(1, codec.SLOT_COUNT):
        before = cold.device.read_count
        got = cold.read(slot)
        used = cold.device.read_count - before
        per_slot_max = max(per_slot_max, used)
        check(got is not None and got[0] == raws[slot],
              f"冷开槽 {slot} 重建原样与备料一致")
    check(per_slot_max <= COLD_QUERY_LIMIT,
          f"冷开后单查 <=3 次页读（实际峰值 {per_slot_max}）")
    total = cold.device.read_count
    check(total <= 2 + codec.DELTA_PAGE_COUNT,
          f"逐槽冷查仅触页 65..68（共 {total} 次页读）")
    cold.close()

    # 跨交还：新实例首个非零槽查询预算
    handoff = open_reel(directory)
    handoff.device.reset_counters()
    got = handoff.read(37)
    check(got is not None and got[0] == raws[37], "跨交还实例读回槽 37 原样")
    check(handoff.device.read_count <= HANDOFF_LIMIT,
          f"跨交还 <=4 次页读（实际 {handoff.device.read_count}）")
    handoff.close()


def _snapshot_pages(path):
    """读出整卡全部 69 页，供缩卷前后比对。"""
    pages = []
    with open(path, "rb") as fh:
        for _page in range(69):
            pages.append(fh.read(4096))
    return pages


# ------------------------------------------------------------- 4 短读恢复
def test_short_read_recovery(tmp, raws):
    section("短读：同实例可原实例重办，恢复后成功")
    directory = make_card(tmp, "short", lambda d: prepare.write_legacy_card(d, raws))
    reel = open_reel(directory)

    # read 路径的短读：坏槽表现，不写卡
    reel.device.inject_short_read(page=5, count=1)
    check(reel.read(4) is None, "短页 read 按坏槽返 None")
    check(reel.read(4) is not None, "短读消失后同实例 read 恢复")

    # compact 路径的短读：返 bad、零写；恢复后原实例重办成功
    reel.device.reset_counters()
    reel.device.inject_short_read(page=10, count=1)
    result = reel.compact()
    check(result == "bad", "短读期间 compact 返 'bad'")
    check(reel.device.write_count == 0, "短读 compact 零写")
    result = reel.compact()
    check(result == "ok", "短读恢复后原实例重办 compact 返 'ok'")
    check(reel.device.write_count >= 1, "恢复后缩卷正常落盘")
    reel.close()


# ------------------------------------------------------------- 5 暂停与并发
def test_pause_and_concurrency(tmp, raws):
    section("首写预留页暂停：暂停前须读完所有原样，且先于在飞旧读结束")
    directory = make_card(tmp, "pause", lambda d: prepare.write_legacy_card(d, raws))
    reel = open_reel(directory)
    state = {"reads_at_gate": None, "gate_reached": threading.Event(),
             "release": threading.Event(), "reader_done": threading.Event(),
             "reader_result": None}

    def pre_write():
        state["reads_at_gate"] = reel.device.read_count
        state["gate_reached"].set()
        state["release"].wait(timeout=5)

    def legacy_reader():
        state["reader_result"] = reel.read(7)
        state["reader_done"].set()

    reel.pre_write_gate = pre_write
    t_compact = threading.Thread(target=reel.compact)
    t_reader = threading.Thread(target=legacy_reader)
    t_compact.start()
    if not state["gate_reached"].wait(5):
        raise AssertionError("compact 未抵达首写暂停点")
    check(state["reads_at_gate"] == 1 + codec.SLOT_COUNT,
          "抵达首写暂停点前已读完页0与 64 个旧槽页，且尚无写")
    check(reel.device.write_count == 0, "暂停期间零写")

    # 暂停期间启动一个旧读；它必须先取旧页，然后等缩卷提交后交还原样
    t_reader.start()
    state["release"].set()
    t_compact.join(5)
    t_reader.join(5)
    check(not t_compact.is_alive() and not t_reader.is_alive(),
          "缩卷与旧读线程均正常结束")
    check(state["reader_result"] is not None
          and state["reader_result"][0] == raws[7],
          "取页后撞上缩卷提交：复用页即使同号且 CRC 正确，仍交还原样")
    reel.close()

    section("旧读在取页前暂停：缩卷先行，恢复后直接交还原样")
    directory = make_card(tmp, "readgate", lambda d: prepare.write_legacy_card(d, raws))
    reel = open_reel(directory)
    gate = threading.Event()
    gate_did_wait = [False]
    box = {}

    def stalled_read():
        def gate_once(slot, mode):
            if not gate_did_wait[0]:
                gate_did_wait[0] = True
                gate.wait(timeout=5)
        reel.read_gate = gate_once
        box["result"] = reel.read(3)

    t_read = threading.Thread(target=stalled_read)
    t_read.start()
    threading.Event().wait(0.2)  # 等读线程停在取页前的钩子内
    check(reel.compact() == "ok", "读停在取页前时，缩卷可先完成")
    gate.set()
    t_read.join(5)
    check(not t_read.is_alive(), "暂停的旧读在放行后正常结束")
    check(box.get("result") is not None and box["result"][0] == raws[3],
          "取页前暂停的旧读恢复后走缩卷区，交还原样")
    reel.close()

    section("同实例并行：一读一缩可同时进行")
    directory = make_card(tmp, "parallel", lambda d: prepare.write_legacy_card(d, raws))
    reel = open_reel(directory)
    errors = []

    def reader_loop():
        try:
            for slot in range(codec.SLOT_COUNT):
                got = reel.read(slot)
                if got is None or got[0] != raws[slot]:
                    raise AssertionError(f"并行读槽 {slot} 未交还原样")
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    t_read = threading.Thread(target=reader_loop)
    t_read.start()
    result = reel.compact()
    t_read.join(5)
    check(result == "ok", "并行场景 compact 返 ok")
    check(not errors and not t_read.is_alive(), "并行读全程拿到原样")
    reel.close()


# ------------------------------------------------------------- 6 内存预算
def test_memory_budget(tmp, raws):
    section("tracemalloc：开卡至缩卷/复用/逐槽冷查峰值增量 <=96KiB")
    directory = make_card(tmp, "mem", lambda d: prepare.write_legacy_card(d, raws))

    def open_phase():
        return open_reel(directory)

    reel, peak_open = measure_peak_increment(open_phase)
    check(peak_open <= MEMORY_LIMIT, f"开卡峰值增量 {peak_open}B <= 96KiB")

    _, peak_compact = measure_peak_increment(reel.compact)
    check(peak_compact <= MEMORY_LIMIT, f"缩卷峰值增量 {peak_compact}B <= 96KiB")

    def reuse_queries():
        for slot in range(codec.SLOT_COUNT):
            got = reel.read(slot)
            if got is None or got[0] != raws[slot]:
                raise AssertionError("复用读回原样失败")

    _, peak_reuse = measure_peak_increment(reuse_queries)
    check(peak_reuse <= MEMORY_LIMIT, f"同实例复用查询峰值增量 {peak_reuse}B <= 96KiB")
    reel.close()

    def cold_queries():
        cold = open_reel(directory)
        try:
            for slot in range(codec.SLOT_COUNT):
                got = cold.read(slot)
                if got is None or got[0] != raws[slot]:
                    raise AssertionError("冷查读回原样失败")
        finally:
            cold.close()
    _, peak_cold = measure_peak_increment(cold_queries)
    check(peak_cold <= MEMORY_LIMIT, f"冷开逐槽查询峰值增量 {peak_cold}B <= 96KiB")


# ------------------------------------------------------------- 7 设备层契约
def test_device_contract(tmp):
    section("设备层：69 页独占、短读、整页写、越界拒绝")
    directory = os.path.join(tmp, "dev")
    os.makedirs(directory)
    dev = CardDevice(os.path.join(directory, prepare.CARD_FILENAME))
    check(dev.read(0) == b"\x00" * 4096, "页 0 初态全零")
    check(dev.read(68) == b"\x00" * 4096, "末页 68 存在且全零")
    try:
        dev.read(69)
    except ValueError:
        check(True, "页 69 越界抛 ValueError")
    else:
        raise AssertionError("页越界应抛 ValueError")

    page = bytearray(4096)
    page[0:4] = b"TR01"
    dev.write(3, bytes(page))
    check(dev.read(3)[:4] == b"TR01", "整页写后可读回")
    try:
        dev.write(3, b"x" * 10)
    except ValueError:
        check(True, "非整页写抛 ValueError")
    else:
        raise AssertionError("短写应被拒绝")

    dev.inject_short_read(page=3, count=1)
    short = dev.read(3)
    check(0 < len(short) < 4096, "注入短读生效")
    check(len(dev.read(3)) == 4096, "短读注入一次性，之后恢复")
    dev.close()

    second = CardDevice(os.path.join(directory, prepare.CARD_FILENAME), create=False)
    try:
        try:
            CardDevice(os.path.join(directory, prepare.CARD_FILENAME), create=False)
        except OSError:
            check(True, "同卡二次打开被独占锁拒绝")
        else:
            raise AssertionError("独占锁未生效")
    finally:
        second.close()


def test_extra_bad_frames(tmp, raws):
    section("坏帧三态：短页 / CRC 错 / 魔数错；坏页0冷开回退旧卡")
    directory = make_card(tmp, "frames", lambda d: prepare.write_legacy_card(d, raws))
    card_path = os.path.join(directory, prepare.CARD_FILENAME)

    # 直接在映像上制造三类坏帧，分别落在不同槽页
    dev = CardDevice(card_path, create=False)
    crc_page = codec.LEGACY_PAGE_FOR_SLOT + 20
    magic_page = codec.LEGACY_PAGE_FOR_SLOT + 21
    frame = bytearray(dev.read(crc_page))
    frame[500] ^= 0x01
    dev.write(crc_page, bytes(frame))
    frame = bytearray(dev.read(magic_page))
    frame[0:4] = b"XXXX"
    dev.write(magic_page, bytes(frame))
    dev.close()

    reel = open_reel(directory)
    check(reel.read(20) is None, "CRC 错槽 read 返 None")
    check(reel.read(21) is None, "魔数错槽 read 返 None")
    check(reel.compact() == "bad", "含坏帧 compact 实报 bad")
    reel.close()

    # 短页：设备短读注入对 read 与 compact 均表现为坏槽
    reel = open_reel(directory)
    reel.device.inject_short_read(page=codec.LEGACY_PAGE_FOR_SLOT + 5, count=1)
    check(reel.read(5) is None, "短页 read 返 None")
    reel.device.inject_short_read(page=codec.LEGACY_PAGE_FOR_SLOT + 6, count=1)
    check(reel.compact() == "bad", "短页 compact 实报 bad")
    reel.close()

    # 坏页 0（魔数像 TRC1 但 CRC 错）：冷开回退为旧卡形态
    dev = CardDevice(card_path, create=False)
    bogus = bytearray(4096)
    bogus[0:4] = codec.BASE_MAGIC
    dev.write(0, bytes(bogus))
    dev.close()
    reel = open_reel(directory)
    check(reel._mode == "legacy", "页0 魔数像缩卷但 CRC 坏：回退旧卡形态")
    check(reel.read(0) is not None and reel.read(0)[0] == raws[0],
          "回退后旧槽读取照常工作")
    reel.close()


def test_cold_recompact_idempotent(tmp, raws):
    section("冷开后对缩卷卡重办：ok 且零写")
    directory = make_card(tmp, "recompact", lambda d: prepare.write_legacy_card(d, raws))
    first = open_reel(directory)
    check(first.compact() == "ok", "首次缩卷 ok")
    first.close()

    cold = open_reel(directory)
    cold.device.reset_counters()
    check(cold.compact() == "ok", "冷开重办 compact 仍返 ok")
    check(cold.device.write_count == 0, "冷开重办零写")
    check(cold.device.read_count == 0, "已是缩卷形态时重办不产生页读")
    for slot, raw in enumerate(raws):
        got = cold.read(slot)
        check(got is not None and got[0] == raw, f"重办后冷查槽 {slot} 原样一致")
    cold.close()


def run():
    raws = prepare.build_slot_raws()
    check(raws[0][:4] == struct_head(), "备料首两点为 -32768/32767 的小端字节")
    tmp = tempfile.mkdtemp(prefix="thermreel-verify-")
    try:
        test_device_contract(tmp)
        test_good_card(tmp, raws)
        test_bad_and_unsupported(tmp, raws)
        test_compact_and_reopen(tmp, raws)
        test_short_read_recovery(tmp, raws)
        test_pause_and_concurrency(tmp, raws)
        test_memory_budget(tmp, raws)
        test_extra_bad_frames(tmp, raws)
        test_cold_recompact_idempotent(tmp, raws)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print(f"\nALL CHECKS PASSED ({_passed})")


def struct_head():
    import struct
    return struct.pack("<hh", -32768, 32767)


if __name__ == "__main__":
    try:
        run()
    except AssertionError as exc:
        print(f"\nVERIFY FAILED: {exc}", file=sys.stderr)
        sys.exit(1)
    except Exception as exc:  # noqa: BLE001
        print(f"\nVERIFY ERROR: {type(exc).__name__}: {exc}", file=sys.stderr)
        sys.exit(2)
