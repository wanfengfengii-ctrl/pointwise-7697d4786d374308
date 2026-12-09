# thermreel：轨旁质检边查样边缩卷

## 模型

一张卡是目录下的单个定长映像 `reel.card`，独占 **69 个页、每页 4096B**：

| 页 | 用途 |
| --- | --- |
| 0 | 预留页；全新卡为全零，缩卷后为 TRC1 基准页（槽 0 原样） |
| 1..64 | 旧槽页，槽号 = 页号 − 1（TR01 帧） |
| 65..68 | 缩卷预留差量区（TRD1 帧，逐页自描述） |

`thermreel.open(d)` 以文件锁独占打开卡（同卡二次打开抛 `OSError`），
返回的句柄同时提供页级 IO 与卷盘语义。

## 公开接口

```python
from thermreel import open

reel = open("card-dir")
reel.read(i)        # (原样 4080B, 有符号极差)；坏槽返 None；非法槽号抛 ValueError
reel.compact()      # "ok" | "bad" | "unsupported"
reel.close()
```

- 页级 IO 仍可用：`reel.read_page(p)` / `reel.write_page(p, b)`，
  或委托别名 `reel.device.read(p)`（可短读）、`reel.device.write(p, b)`（整页写）。
- 底层设备 `thermreel.CardDevice` 提供 `read_count/write_count`、
  `reset_counters()`、`inject_short_read(page, count)` 与读写钩子，供测试使用。

## 帧格式（整数小端，CRC 覆盖尾前 4092 字节）

- **TR01 旧槽页**：`b"TR01"` + u32 槽号 + 4 零字节 + 4080B i16 原样 + u32 CRC32。
  短页、魔数/槽号/保留字段错、CRC 错一律判坏槽。
- **TRC1 基准页（页 0）**：与 TR01 同构，槽号固定 0，存放槽 0 原样。
- **TRD1 差量页（65..68）**：`b"TRD1"` + u32 净荷长度 + 净荷 + u32 CRC32。
  首页净荷开头是 63 槽跳转表（每槽 `u8 相对页号 + u16 帧内偏移`），
  其后为定长 3 字节记录 `u16 点号 + i8 有符号差值`；记录不跨页。

## compact 语义

1. 流式扫描 64 个旧槽页（只读不写，页读完即弃，堆上不囤积原样）。
   遇坏槽立即返 **`bad`**、零写。
2. 整卡完整时逐点比对槽 0：任一点绝对差 > 16 即返 **`unsupported`**、零写。
3. 通过后在首写预留页前等待所有在飞旧读结束（`pre_write_gate` 钩子处暂停），
   再写差量区与页 0（页 0 最后提交形态切换），返 **`ok`**。
4. 同实例或冷开重办：已是缩卷形态，直接返 `ok`，零页读、零写。
5. 短读恢复后可在**同一实例**上重办成功。

缩卷后冷开与新查只触碰页 0 与页 65..68，绝不回读旧槽页；
即使旧槽页号相同且 CRC 正确，取页后撞上缩卷提交的读仍交还原样（从差量区重建）。

## 性能预算（本工程实测，见 `scripts/verify.py`）

- 冷开后单次查样 ≤ 3 次页读，跨交还 ≤ 4 次（开卡自身的页读另计）；
  本备料数据全部落在一个差量页内，实测冷查单槽 1 次页读、槽 0 为 0 次额外页读。
- tracemalloc 峰值增量（开卡 / 缩卷 / 复用查询 / 冷开逐槽查）均 ≤ 96KiB，
  除卡映像外只用进程堆，不产生临时文件。

## 运行清单

`.pointwise-runtime.json`（v1 / cli）：

- `setup`：`python3 -B scripts/prepare.py`，在 `cards/` 下备料（好卡/坏卡/超差卡）；
- `verify`：`python3 -B scripts/verify.py`，325 项契约检查，失败非零退出；
- `demo`：`python3 -B scripts/demo.py`，实报拒坏、缩卷及复用读回的真实输出。

## 备料约定

槽 0 = `Random(9173).randbytes(4080)`，前两个 i16 点强制为
−32768、32767（有符号极差 65535）；槽 1..63 各在槽 0 基础上对
16 个不同点翻转最低位（确定性 RNG，种子 `9173 + 槽号`）。
