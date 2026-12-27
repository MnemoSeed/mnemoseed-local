# 640 分阶段读路径回退可见性设计 v1（#640）

状态：FROZEN（独立设计复核 CLOSABLE 后冻结；实现前合同不得改动）
日期：2026-12-27
关联 issue：#640（来源：PR #634 评审；`src/mnemoseed_local/eval/read_path_stages.py`）
基线：main `ccf814bf7d2a41f0735923dd752467e1270e3e2c`

## 问题

- `staged_search` 复刻生产读路径 `_split_search`，并捕获稀疏失败后回退到 dense-window 融合：稀疏评分快照失败时改用 `rank_with_slots`；稀疏候选并集或并集融合失败时改用 `_window_fusion_hits`。
- `measure_stores` 的 `fidelity` 只比较命中（stamp 全部字段、融合分数与顺序）。当生产与 staged 都走回退时，两边命中可以完全相同，`mismatches` 为 0，记录无法说明被计时的 `hydrate` / `fuse` 是否实际走了 sparse union 路径。
- #640 要求把 staged 回退与命中保真分开计数、报告；不改变回退结果，不触碰生产计数器，不新增计时阶段。

## 合同

### C1 单样本回退识别

`staged_search` 为每个样本记录 `fallbacks: dict[str, int]`，键固定为 `sparse_scoring` 与 `sparse_union`，每键取 `0` 或 `1`。判定与生产 `_split_search` 的条件同构（`sparse_snapshot_error is not None or sparse_full_scores is None`）：

- `sparse_scoring=1`：稀疏查询生效（`sparse` 非空、稀疏融合权重大于 0 且 `_SPARSE_UNION_ENABLED` 为真），但稀疏评分快照没有产出分数（`rank_with_slots_and_sparse` 抛错，或返回的 `sparse_full_scores` 为 `None`）。此时 staged pass 用 dense 排序并在融合阶段走 dense-window 回退；并集阶段不再尝试，因此同一本 `sparse_scoring` 与 `sparse_union` 不同时为 `1`。
- `sparse_union=1`：稀疏评分成功产出分数之后，`_sparse_union_candidates(...)` 抛错（异常导致 walk 未产出），或最终 `_union_hits(...)` 抛错，于是回退到 `_window_fusion_hits(...)`。空 `_UniqueWalk([], {})` 是成功结果（例如没有正稀疏分），生产照常进入 `_union_hits`，不计为回退。生产 `_split_search` 的 try 块同时覆盖候选并集与并集融合；staged pass 也覆盖这两处，成功路径的命中结果不变。
- 非回退：`sparse is None`（没有稀疏查询，或稀疏融合权重不大于 0）或 `driver_module._SPARSE_UNION_ENABLED` 为 `False` 时，走既定配置路径，不计回退。
- staged 回退只使用自己的局部计数，不读取、不修改生产计数器 `_sparse_union_failure_count`（也不调用生产 `_sparse_union_fallback`）。
- 不改 `STAGES`、阶段名称、回退结果或各段计时归属：评分失败仍落在 `face_rank` 与 `fuse` 内，并集失败仍落在 `hydrate` 与 `fuse` 内。

### C2 记录聚合

`measure_stores` 将每个样本（repeat × probe）的 `staged.fallbacks` 聚合到记录顶层 `fallbacks`：

```json
"fallbacks": {
  "with_fallback": 0,
  "sparse_scoring": 0,
  "sparse_union": 0
}
```

- `with_fallback` 按样本布尔 OR 计数（任一回退键为 `1` 的样本数）；当前两种原因互斥，故恒有 `with_fallback == sparse_scoring + sparse_union`，但聚合不得用求和代替布尔 OR。
- 既有 `counts`、`fidelity` 的键与语义不变；`fidelity` 仍只表示生产与 staged 命中是否一致，不再被当作“走了并集路径”的证据。
- 不新增逐样本异常信息或 `first_example`；本切片只报告聚合计数。

### C3 渲染与声明

- `render_markdown` 在 "Fidelity against the real search" 之后新增 "Staged fallbacks" 段（当记录含 `fallbacks` 时）：
  - `samples with a staged fallback: <fallbacks.with_fallback> of <record.samples>`
  - `sparse scoring fallbacks: <fallbacks.sparse_scoring>`
  - `sparse union fallbacks: <fallbacks.sparse_union>`
  - 明确说明：非零计数表示这些计时样本走的是 dense-window 回退而非 sparse union；命中一致不能证明走了并集路径。
- 旧记录兼容：记录缺少 `fallbacks` 键（本仪器计数前写出的记录）时，不新增 "Staged fallbacks" 标题；在 Fidelity 段之后仅追加一行 `- staged fallbacks: not counted (record written before the instrument counted fallbacks)`，不得渲染成 0 或任何计数值。
- `_DISCLOSURES` 中关于稀疏失败回退的披露句更新为：回退路径由 `fallbacks` 块单独报告；生产单一计数器 `_sparse_union_failure_count` 同时覆盖评分快照失败与并集/融合失败，与 staged 拆分的 `sparse_scoring` / `sparse_union` 不是同名同义；本仪器不读取也不改动生产计数器。

### C4 测试预言（红先绿后）

- 干净成功运行：`staged.fallbacks == {"sparse_scoring": 0, "sparse_union": 0}`，`measure_stores` 记录 `fallbacks == {"with_fallback": 0, "sparse_scoring": 0, "sparse_union": 0}`，既有 `fidelity` 与命中不变。
- 强制 `rank_with_slots_and_sparse` 抛错：记录 `with_fallback=1`、`sparse_scoring=1`、`sparse_union=0`；生产与 staged 同走回退，`fidelity["mismatches"] == 0` 且命中等于真实搜索。
- 强制 `rank_with_slots_and_sparse` 正常返回 `None` 分数向量：同样记 `sparse_scoring=1`，不得漏计为 0。
- 强制 `_sparse_union_candidates` 抛错：记录 `with_fallback=1`、`sparse_union=1`、`sparse_scoring=0`；`fidelity["mismatches"] == 0` 且命中等于真实搜索。
- 强制 `_union_hits` 抛错：staged pass 捕获并回退，记录 `sparse_union=1`；`fidelity["mismatches"] == 0` 且命中等于真实搜索。
- 计数器中立：直接调用 `staged_search` 的强制失败用例中，调用前后的 `driver_module.sparse_union_failures()` 不变（生产 `search` 自行递增不计入 staged 回退）。
- 配置内非回退路径（`sparse is None` 或稀疏权重不大于 0）记录零回退，即使返回结果与回退路径相同。
- Markdown 渲染零回退、非零回退与缺少 `fallbacks` 的旧记录三种情况：含 `fallbacks` 的记录出现 "Staged fallbacks" 标题及对应数字；旧记录不出现 "Staged fallbacks" 标题与 `samples with a staged fallback`，只出现 `- staged fallbacks: not counted (record written before the instrument counted fallbacks)` 行（针对该行断言，不要求全文不含 `0`）。
- 每条新测试须在对应实现缺失（或回退漏计、旧记录谎报 0）时变红；变异核验作为独立 QA 的查验项。

### C5 范围与切片

单切片；允许改动文件：

- `src/mnemoseed_local/eval/read_path_stages.py`
- `tests/test_eval_read_path_stages.py`
- `docs/zh/design/640-staged-fallback-visibility-v1.md`

不做：改变回退条件或结果、读取/修改生产计数器、调用生产回退函数、新增计时阶段或阶段名、改变 `fidelity` 含义、改动产品读路径或存储内核、调参或真实语料评测。

## 验收

- 上述测试先红后绿；全量门禁 `uv run pytest -q`、`ruff check`、`ruff format --check`、`mypy src` 全绿。
- 独立对抗性 QA 判词 CLOSABLE（0 BLOCKER），CI 全部必需检查绿色后 squash 合并且 `Closes #640`。

## 理论锚

本设计只增加评测仪器的可见性，不引入或改动记忆行为机制，不借用新的理论锚；不改变既有 R4/R47 等锚点的适用范围。
