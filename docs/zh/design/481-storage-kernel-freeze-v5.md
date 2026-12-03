# #481 存储内核：设计冻结（v5），2026-12-03

状态：**FROZEN**。独立设计 QA（solution-architect 席 `ses_dc581397affe…`，同族已披露）第五轮判 **CLOSABLE（confidence high）**。

## 冻结字节

下表是**仓库 blob 的 LF 字节**上的 SHA-256（Windows 检出会把它们转成 CRLF，那组哈希不适用）。

| 工件 | SHA-256 |
|---|---|
| `docs/zh/design/481-storage-kernel-v2.md` | `5F9722FE3DA8157C5127FE36BA60C46969AEC0BE004D939323590738CEDCF947` |
| `docs/zh/design/481-storage-kernel-slices-v2.md` | `4948552D6E88434AF70EF78F99F1B4E503503E9311B9A0487A2D3A1F35CA04E3` |
| `docs/zh/design/481-storage-kernel-v3-delta.md` | `D2AA29102406D207DF6DDF4E33FC8856CE001DC6B2250095AB825C4952B3E833` |
| `docs/zh/design/481-storage-kernel-v4-delta.md` | `0BE83BD2E76E231436440EA113D4BC1D5C935A1348DC7F52D7BD8E8E94CB5A98` |
| `docs/zh/design/481-storage-kernel-v5-delta.md` | `AFAAA619B71749BECE834B8735B0A801C6F8C36D1F8664C4AA9C4BA8C87D9044` |

合读顺序：v2 正文 → v3 delta → v4 delta → v5 delta（后者覆盖前者，未覆盖处保持前文）。

## 判词链

| 轮 | 判词 | 关键内容 |
|---|---|---|
| v1 | NOT CLOSABLE 5B/13I/8N | 准入 SQL 查不存在的列；S1「无行为变化」不成立；删掉 #472 读窗口不变式；pin 无消费者；下限后置自造风险 |
| v2 | NOT CLOSABLE，仅 2 个 v2 新引入阻塞 | `last_insert_rowid()` 不单调；融合放在截断前使 AC-2 构造上不可达 |
| v3 | NOT CLOSABLE，仅 2 阻塞 | 向量面身份放内存、重启归零；播种计数门不是完整性检查且整批持锁 |
| v4 | NOT CLOSABLE，1 阻塞 | 覆盖式播种会在重启后把已强化权重静默回退 |
| v5 | **CLOSABLE** | 全部关闭；剩两条为实现层前置（见下） |

## 进入 S2 前必须先定的两条（不阻塞 S1）

1. **播种完整性计数**：`ON CONFLICT DO NOTHING` 下被跳过的行贡献 0 次更改，因此完整性必须按**读取的源行数**计，不能按 rowcount；否则「崩溃→重启→重新播种」时 `seed_state` 永远写不成 `complete`，`split` 永久拒绝服务（该失败是**响亮**的，不是静默）。
2. **向量面标记的生命周期**：现有 home 没有 `chunks.face.json`，缺失必须解读为「没有向量面有效」（失败即拒绝）并在首次打开时生成；且该旁挂文件与 Lance 自己的 `latest_version_hint.json` 同级，存在 Windows `os error 5` 的争用类别。二选一：(a) 放进 `_write_lock` 内的同一次提交；(b) 放弃计数器，把向量面做成**只追加的子集缓存**（未命中回源并追加，删除按 id 失效）。**S2 设计时须显式选定其一并记录被否决者的理由。**

## 冻结范围

S1–S4 为工程范围，S5（ANN + 物化带）**不在本批**，须另立设计门。本冻结不含工程授权；工程派发需 owner 的 start。

## AC 一览（冻结）

AC-1 向量表 Δ=0；AC-2 同 seed 同查询集逐字节相等（前置：先测 legacy 端到端基线）；AC-3 播种逐位相等 + 有限且在 [0,1]；AC-4 缺行四场景；AC-5a matmul ≤8 ms / AC-5b 端到端 ≤1.15× legacy；AC-6 迁移 dry-run/回滚；AC-7 #472 文档 supersede 横幅（碎片常量归属 481）。
