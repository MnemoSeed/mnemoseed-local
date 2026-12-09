# S5′ 设计 delta r3：S5d 的第 2 步与三处口径更正

> 基线：`481-s5-prime-v1.md`（`d153423`）、delta r1（`d6f70ee`）、delta r2（`471b42c`）。S5d 的独立 QA 判 CLOSABLE（0 BLOCKER / 3 IMPORTANT / 4 NIT），指出一处**真实的行为变化**与两处与代码不符的措辞。owner 2026-12-09 裁定：**保留 dense、追认 tie-break 修正**。本文件追加该裁定与实测；冻结正文不重写。

## R11 — 第 2 步改走整矩阵 matvec，并追认它对精确平局的影响

S5d 原定范围（v1 §5）是「band 缓存 + 回退分支」，即第 1 步。实现把第 2 步也接进了 band：当入选集 ≥ 矩阵 25%（`_DENSE_SELECTION_SHARE`）时，用一次整矩阵 matvec 取代逐行 gather。成本从 **48.3 → 22.4 ms（2.2×）**。

代价是一次**行为修正**，必须记录而不是当成纯成本：

- 语料里有两行向量完全相同。旧的 gather 路径给它们 `1.0` 与 `0.99999988`（1 ulp 之差），**顺序由舍入决定**；dense 路径得到精确平局，按 §3 的 tie-break（chunk-id 序）决定。
- 120 条查询里 **1 条**的 top-20 第 6 名因此换了行，另 2 条只差最后一位（max |Δsim| 1.79e-7）。**旧路径才是违反 §3 tie-break 的那一个。**
- 因此 `_DENSE_SELECTION_SHARE` 不是纯延迟旋钮：它能在精确平局上改变答案。任何「base 与 band 逐字节相同」的声明都是**错的**——parity 的口径是 **band vs 强制投影扫描**（120/120 一致），不是 base vs band。

**owner 裁定**：保留 dense，追认这次 tie-break 修正；`vector_face` 的注释、PR 与记录必须改成「两读相差一 ulp，平局时开关可改变答案」，不得再写逐元素相同。

## R12 — 隔离面的 fail-open 只有第 1 步

v1 §3 写「band 构建失败 → 回退投影扫描」，QA 注入后实测为**fail-closed**：矩阵是唯一的评分读路径，构建失败只能按 R39 拒绝并退避（`face_state=degraded`，1 s 后重试），**没有第二条排序路径可回退**。实际 fail-open 的只有**第 1 步**（band 的 `select` 失败 → 投影扫描，log 一次，重建前不重试）。裁定：§3 的那一条按 v1 §4.4 / R39 更正为「第 1 步 fail-open；face 构建失败仍拒绝 + 退避」，与代码一致。

## R13 — 记录与 oracle 的补足

- **测量记录**：本片此前只有 commit message 与报告里的数字（`bec102bd…`、29.2→3.0、94.46 MiB）。本节即其记录：21,894 行 compacted 形状下 admit 29.21 → **2.97**、face_rank 48.29 → **22.43**、search 总计 166.01 → **108.82**（p50 ms）；未 compacted：admit 203.42 → 3.95、总计 860.65 → 610.03（hydrate 565 未动）；band **94.46 MiB**（矩阵 94.07 + 列数组 0.39 = 矩阵之上 18.7 B/行），构建 0.43 s；170k 合成投影 **733.5 MiB**、`select` 37.2 ms、`rank` 401 ms（S5h 的触发输入）。
- **两条缺失 oracle**：增量写之后 `ingested_at` 列必须进入 band（删掉那一行赋值会让带摄取窗的读**静默丢新行**），以及 band 在一次重建后必须恢复（`_band_failures` 复位）。二者当前都是绿着可删的。
- **两处措辞**：`vector_face` 的「逐元素相同」按 R11 更正；epoch 一句按实测更正——NULL 摄取时间**已修成一致**：`FaceRow` 存 `nan`，带窗的两种比较都不成立，所以带窗读排除它、无窗读保留它，与 SQL 完全相同（一条 `nan` 赋值，不新增数组）。**残留一处**：NULL 的 `consolidated` 旗标 band 读作 false 而扫描 `= false` 排除它——需要 `FaceRow.consolidated` 之外的三态，产品路径不产生，句子改为如实标注该分歧。
