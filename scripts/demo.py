"""终端演示：实报拒坏 -> 缩卷 -> 同实例/冷开复用读回。

运行：python3 -B scripts/demo.py
演示卡在系统临时目录中现造现用，不污染源树；输出全部为真实处理结果。
"""

import os
import shutil
import struct
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from thermreel import open_reel  # noqa: E402
from scripts import prepare  # noqa: E402


def hr(title):
    print(f"\n=== {title} ===")


def main():
    workdir = tempfile.mkdtemp(prefix="thermreel-demo-")
    try:
        raws = prepare.build_slot_raws()
        bad_dir = os.path.join(workdir, "bad-card")
        good_dir = os.path.join(workdir, "good-card")
        os.makedirs(bad_dir)
        os.makedirs(good_dir)
        prepare.write_legacy_card(bad_dir, raws)
        bad_slot = prepare.build_bad_card(bad_dir, raws, bad_slot=11)
        prepare.write_legacy_card(good_dir, raws)

        # 1) 受控拒绝：坏槽 read 返 None、compact 实报 bad 且零写
        hr("场景一：坏卡受控拒绝")
        reel = open_reel(bad_dir)
        good = reel.read(0)
        broken = reel.read(bad_slot)
        print(f"read(0)  正常槽: 原样 {len(good[0])}B, 有符号极差 {good[1]}")
        print(f"read({bad_slot}) 坏槽: {broken!r}（坏槽不抛异常，按契约返 None）")
        writes_before = reel.device.write_count
        verdict = reel.compact()
        print(f"compact() 实报: {verdict!r}；写页次数 "
              f"{reel.device.write_count - writes_before}（拒坏零写）")
        try:
            reel.read(64)
        except ValueError as exc:
            print(f"read(64) 非法槽号: ValueError({exc})")
        reel.close()

        # 2) 超差卡：帧完整但超 16 点，实报 unsupported
        hr("场景二：完整卡超差受控拒绝")
        wild_dir = os.path.join(workdir, "wild-card")
        os.makedirs(wild_dir)
        prepare.write_legacy_card(wild_dir, raws)
        wild_slot, wild_index = prepare.build_unsupported_card(wild_dir, raws)
        reel = open_reel(wild_dir)
        writes_before = reel.device.write_count
        verdict = reel.compact()
        (base_val,) = struct.unpack_from("<h", raws[0], wild_index * 2)
        print(f"槽 {wild_slot} 点 {wild_index} 相对槽0（值 {base_val}）相差 20 点")
        print(f"compact() 实报: {verdict!r}；写页次数 "
              f"{reel.device.write_count - writes_before}（零写）")
        reel.close()

        # 3) 缩卷成功：仅写页 0/65..68，重办零写
        hr("场景三：好卡缩卷")
        reel = open_reel(good_dir)
        reel.device.reset_counters()
        verdict = reel.compact()
        writes = reel.device.write_count
        verdict_again = reel.compact()
        print(f"首次 compact(): {verdict!r}，写 {writes} 页（页0 + 差量区）")
        print(f"重办 compact(): {verdict_again!r}，新增写页 "
              f"{reel.device.write_count - writes} 次（幂等零写）")

        # 4) 同实例复用读回：只从页 0/65..68 取原样
        hr("场景四：同实例复用读回")
        reel.device.reset_counters()
        sample_slots = (0, 1, 11, 63)
        for slot in sample_slots:
            got = reel.read(slot)
            match = got[0] == raws[slot]
            print(f"read({slot:2d}): 原样 {len(got[0])}B, 极差 {got[1]:6d}, "
                  f"与备料逐字节一致={match}")
        print(f"同实例 {len(sample_slots)} 次查样实际页读: "
              f"{reel.device.read_count} 次")
        reel.close()

        # 5) 冷开复用：新查只从页 0 及 65..68 取原样
        hr("场景五：冷开后新查（不回读旧槽页 1..64）")
        cold = open_reel(good_dir)
        print(f"冷开识别形态: {cold._mode}")
        cold.device.reset_counters()
        slot = 37
        got = cold.read(slot)
        print(f"冷开 read({slot}): 原样 {len(got[0])}B, 极差 {got[1]}, "
              f"与备料一致={got[0] == raws[slot]}")
        print(f"本次查样页读: {cold.device.read_count} 次"
              f"（预算 <=3；跨交还预算 <=4，开卡页读另计）")
        cold.close()

        print("\nDEMO OK")
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


if __name__ == "__main__":
    main()
