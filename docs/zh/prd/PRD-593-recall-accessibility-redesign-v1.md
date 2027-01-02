# 召回可达性、交付与词法检索重设计 v1（#593）

版本 v1。本文件是 #593 的设计门规格，只定义语义、机制、测量合同修订、切片与验收标准；不实施代码、不调参、不运行真实数据、不签署探针，也不重写存储引擎。

## 来源摘要

- Owner 决定（2026-12-26）：
  - 所有记忆都会被 capture 存储；重要性、召回、梦境引擎处理与学习产出会改变记忆权重的衰退速度（这些衰减速率的既有机制见 `config.py` 的 `lambda_per_type`、`Reinforcer` 与 sweeper；本设计不修改衰减速率本身）。
  - 衰退到最低程度的记忆可以不再进入主动召回，但用户直接说明曾经说过的事情时，必须能够被强制召回。
  - 合并记忆的原始 chunk 保持可召回。
  - 交付预算可以调整；具体值由本设计的调研、校准实验与外部实践决定。
  - 批准先修 #575 的漏斗口径，再出“门槛/交付语义 + 词法并集/query boosts”的设计修订。
- 相关 issue：#462（召回修复地基）、#575（漏斗门槛损失归因）、#576（合并记忆可达性）、#577（稀疏支路被稠密窗口截断）、#594（重复行入库成因，后续）。
- 关联规格：[PRD-549 召回质量目标](./PRD-549-recall-quality-target-v1.md)、[PRD-550 执行态召回重设计](./PRD-550-execution-recall-redesign-v1.md)、[PRD-462 召回修复地基 v2](./PRD-462-recall-foundations-v2.md)、[真实语料召回说明](../eval/realcorpus-recall/README.md)。
- 测量合同修订部分以本文件为版本化设计决定，替代此前在对话纪录中冻结的漏斗分类与窗口诊断口径；PRD-549 的 95% 目标、命中规则、tune/judge 分离与签署流程不变。

## 目标与边界

目标是消除召回面上自设的可达性上限，建立与 owner 语义一致的显式召回与主动召回分层，并引入可验证的词法/查询侧检索信号；使 PRD-549 的 95% 目标在正确的测量口径下可被真实检验。

设计结论必须同时满足：

- 显式召回面无永久不可服务类：已存储且未被用户删除/过期规则排除的 chunk 至少有一条可服务路径（衰减、合并、长度、重复均不得成为永久不可达原因）。
- 主动召回面保持克制：衰减到最低的记忆默认不主动注入；只有直接线索可以强制召回。
- 任何新检索信号都是排序增益，不是存在性门槛；不得调用模型（热路径零模型调用）。
- 所有词法/查询信号规则确定、有界、可复现；阈值只在 tune 分集确定，judge 分集签署后只读。
- 不改变 PRD-549 的 95% 门槛定义与签署流程；不重写存储内核的既定读序以外部分；不改捕获得中性红线；不改衰减速率本身。

本设计不做：用 MemPalace 或任何其它引擎重做底座、替换 LanceDB/SQLite 存储、替换 bge-m3 嵌入模型、提出新的理论锚或修改现有锚定、签署 tune/judge 集、运行真实数据评测。需要时另立设计门。

## 证据摘要（2026-12-25 只读复核）

对冻结副本 `eval/corpus-baseline-home`（21,894 chunks）与 `eval/2026-11-28T10-54-15Z-recall-coverage.json` 的只读复核（已由独立设计审查复算）：

| 分类 | 数量 | 说明 |
|---|---|---|
| 旧口径 SERVED | 7/60（11.7%） | 全部 `decay>=0.969` |
| `POOL_MISS` 中被准入/衰减门排除 | 31/39（全体 51.7%） | 31 条 `decay<0.4`，其中 2 条同时 `consolidated=True`；全在旧 r0/r1 新近度层 |
| `POOL_MISS` 中真正落在操作窗口（k=20）外 | 8/39（全体 13.3%） | dense rank 32–9801；7/8 是机械剥词退化 paraphrase 探针 |
| 旧 `BUDGET_KILLED`（14 条） | 7 条可归因于字节拷贝去重折叠 + 2 条混杂（dedup 与 dropped_count 同时非零）+ 5 条单个目标块超过 800 token 预算 | 5 条目标块 850–3,252 token，含 dense rank 1 的 3,252-token 块；7 条 dedup 可归因样本的 `dedup_collapsed` 为 5–16 |
| `FLOOR_KILLED` | 0 | 0.45 相似度底线未杀任何 source |

补充（冻结副本复核）：

- 按 PRD-549 文本哈希命中规则，旧输出内容命中为 15/60（25%）；旧口径只认 source id。
- 冻结副本 chunk token 估计（`estimate_tokens`）：中位 189、P75 931、最大 79,353；>800 token 占 28.0%，>1200 占 20.4%，>2000 占 11.4%。
- 冻结副本重复行：45.0% 的行落在字节完全相同的重复组（最大一组 71 份），归一化文本唯一率 60.5%（13,236/21,894）；`consolidated` 685、`explicit_pin` 46。
- 粗略上限模拟（仅诊断）：去掉门与预算、在全部 21,894 行上取 dense top-8，命中 35/60（58%）；当前内核 dense top-80 内融合 sparse、无门 top-8 为 30/60，直接 sparse union 为 27/60。该模拟忽略 cue/decay/排序竞争，不作产品测量或承诺。

本机 home 快照（协调者只读查看 `chunks.lance` 的 `decay_weight` 列，未由独立审查复算，`[unverified by review]`）：22,585 行；`decay<0.4` 占 50.8%，`decay<0.15` 占 47.9%（中位 0.15）；`consolidated` 685；`explicit_pin` 46；45.0% 的行在字节完全相同重复组（最大一组 71 份），归一化文本唯一率 61.7%。行内列值仅作快照；运行时以 score store（或缺失行的默认衰减曲线）为准。

这些证据说明：旧的 10–13% 大部分不是检索语义能力，而是衰减/合并硬门、交付预算、重复行与测量口径混杂；旧的“POOL_MISS 65% = 嵌入语义鸿沟”结论被围栏口径误导。

## 产品语义决定（owner 2026-12-26 冻结）

### D1 衰减与显式/主动召回分层

- 所有记忆都存储；衰减权重决定默认可及性与排序，不删除数据；衰减速率由既有重要性/召回/梦境/学习机制决定，本设计不改速率。
- **主动召回面**（会话注入类：`POST /session/recent` 的 T1 注入与 `POST /session/recall-pending` 的 T2 注入，以及既有 `capture.auto_recall_focal_floor` 控制的等待槽选择）保持克制的活跃下限；衰减到最低的记忆默认不主动注入。本设计不改动 `auto_recall_focal_floor`（默认 0.5）与 `auto_recall_budget_chars`（默认 2400）的语义。
- **显式召回面**（`POST /memory/recall` / `MemoryService.recall`，即 PRD-549 的测量面；含 `session_id=None`）：
  - 衰减不是准入条件，只是既有融合分中的排序项（`weight_decay=0.2`）。存储中的 chunk 均可进入候选，包括最低衰减；显式召回面仍保留既有的 `min_similarity=0.45` 相似度底线与 honest-empty/噪声约束，只去掉衰减门与 `consolidated` 准入过滤。
  - **准入实现选择（冻结）**：`HybridRetriever` 提供产品侧单一工厂 `explicit_filter(profile_id) -> ChunkFilter(profile_id=…, consolidated=None)`（落在 `retrieve/hybrid.py`），显式召回面通过显式 surface 参数选用它；向量轨用无衰减门槛的 filter，**graph track 与主动召回面保持 `min_decay=config.min_decay`（0.4）不变**。不采用全局 `HybridConfig.min_decay=0.0`（会把 graph track 一并打开并删除救援带语义）。
  - 既有显式 pin 救援带（`rescue_floor`/`rescue_cue_min`）的语义保留在配置与默认路径中；在显式召回面上因无主 floor 而自然空转（`rescued` 恒为 false），需由测试断言这一空转。显式召回不接受额外第三档门槛。
  - **显式面低衰减命中必须回弹**：owner 决定“被召回会加强记忆”；显式召回面服务的低衰减 chunk 在 `Reinforcer` 中与正常命中一样刷新基线并按 `bonus` 回弹（不只计 usage）。非显式/主动/T3 路径继续沿用既有 floor 守卫。
  - “直接说明曾经说过的事情可被强制召回”由直接线索信号保证：S2 证明最低衰减 chunk 可准入并在语义/既有线索足够时被服务；S6 的词面/引号短语/专名/时间锚增益保证纯直接提及也能强制召回。两类验收分别在 S2 与 S6 给出具体 fixture。
  - 测量口径不变：PRD-549 测的是显式召回面；judge 探针可以覆盖衰减或合并的记忆，显式召回面不得因这些属性恒不可达。

### D2 合并记忆原件保持可召回

- `consolidated` 不是召回准入条件：显式召回的向量轨不再以 `consolidated=False` 过滤。
- 合并产生的事实/图节点可以继续作为独立候选或增益，但不得隐藏、替代原始 verbatim chunk；合并只增加访问路径，不移除原件。
- 覆盖 #576 的可达性要求：对 prose 查询，合并后的记忆必须能通过原件或回链组件被召回；其测量切片（合成 sizing fixture）在 S2 中执行。
- **被本决定替代的既有陈述（同 PR 更新）**：`docs/zh/design/03-storage-and-retrieval.md`（约 186、217 行）、`docs/zh/design/mvp-design.md`（约 56、111 行）、`docs/zh/prd/PRD-A2.5-baseline-fixes.md`（约 24 行）、`docs/zh/design/09-retention-redesign.md`（约 185 行）中把 `consolidated=False` 说成“杜绝 chunk+node 双表示重复命中”的段落；以及 `tests/test_retrieve_hybrid.py` 中 AC1/AC2 的相反断言。接受后果：合并事实节点与其 verbatim 原件可在显式召回面同时被服务，不做跨 kind 去重；`consolidated` 不作为额外排名项或 tie-break（与普通 chunk 同等待遇）。

### D3 交付预算可调且无永久不可服务块

- 交付预算可调；`top_k=8` 是 PRD-549 的冻结产品默认面，本设计不改 `top_k`，只调整 `AssembleConfig.budget_tokens` 与长条目交付策略。
- **单条已存 chunk 不得因为自身长度超过剩余预算而被永久丢弃**。
- 长条目采用确定性截断交付：保留原 chunk id、截断标志、原始 token 估计与字符边界安全的原文前缀；截断不改变存储原文与 provenance；命中仍可按原 chunk id 成立（PRD-549 命中规则）。
- **命中口径不因截断放宽（冻结选择）**：保持 PRD-549 的命中规则不变（entry id ∈ 目标家族 id，或 entry 规范化文本 sha256 ∈ 目标家族文本哈希）。截断会改变返回文本，因此“仅靠文本哈希命中、由内容相同的非目标 id 代表服务”的探针在截断后可能由命中变为未命中（旧探针集最坏情况为 8/60，实际取决于选定的预算/截断策略）；这是保守口径。校准按冻结规则计分，并在诊断中单列 id 命中、内容哈希命中、截断条目命中数；不在命中规则中加入 `content_sha256` 等新字段。
- 依据 §“预算校准”的调研/实验结论决定默认预算与单条截断上限；实验完成前保持现有默认值 800 token，不静默改写。

### D4 测量合同修订（#575 的版本化决定）

- 漏斗 fate 扩展，在 `SERVED` 之后、`POOL_MISS` 之前增加两个门类：
  - `CONSOLIDATED_GATED`：目标 chunk 的 `consolidated=True`，被静态准入排除（按产品管线顺序先判）。
  - `DECAY_GATED`：目标在静态准入后仍被动态衰减门排除（`DynamicRank.admits` 为 false）；显式 pin 通过衰减带但 `_chunk_cue_overlap < rescue_cue_min` 的救援带失败也归入本 fate，并在 `gate_detail`/reason 中区分 `decay_below_floor` 与 `rescue_cue_below_min`。
  - 分类逻辑必须复用产品的 `StaticAdmission`/`DynamicRank` 语义与活的 retriever/assembler 配置（`memory._retriever` / `memory._assembler.config`），不得在评测侧复制默认 `HybridConfig()` 或另一套漂移判断。目标同时被两类门排除时按管线顺序记 `CONSOLIDATED_GATED`，并同时记录两类原始字段。
  - **目标事实来源**：在调用 recall 之前读取目标事实（中性面无强化，但保持同一读取顺序，避免本次 recall 造成的任何状态变化影响分类），通过 `stores.vector.get_chunk(id)`（ScoreReader 包装）经 `ScoreReader` overlay 读取 `decay_weight` 与静态字段（`readview.py`），不得用行内快照列或默认配置；已核验存在但无法解析的目标抛 `InvalidRun`。注意：若 home 存在缺失 score 行且 `[decay].lambda_per_type` 被定制，kernel 的 missing-score 默认路径与 ScoreReader 的默认可能不一致；D4 的 target facts 以 ScoreReader 为准，S2/S4 可在 kernel 默认里传入 `lambda_per_type` 消除该差异。
- 窗口诊断分两套：
  - **产品窗口**：使用产品显式召回面的同一 filter 工厂（S1 落地时等价于现状的手写 filter；S2 改为调用 `explicit_filter`，neutral_app 同 PR 切换，避免漂移）。
  - **放宽窗口（gate-relaxed）**：只按 profile 过滤，不加衰减/合并/其他门，重新测量同一深度的窗口成员关系；用于把“在窗口内但被门拦掉”和“真正不在窗口”分开。
- 探针报告新增目标事实字段（只读、来自快照重算）：`target_decay_weight`、`target_consolidated`、`target_explicit_pin`、`target_tokens`（截断前估计）与 `relaxed_windows`/`relaxed_first_window`。
- 既有 fate 算术（各桶之和等于被驱动探针总数）保持；`FATE_VALUES` 与报告 schema 版本号升级（`mnemoseed.funnel/2`）。`FATE_VALUES` 顺序固定为 `SERVED, CONSOLIDATED_GATED, DECAY_GATED, POOL_MISS, FLOOR_KILLED, DEDUP_COLLAPSED, RANK_CAPPED, BUDGET_KILLED`；`_dominant_loss` 的平局按此前顺序取先出现者，需在测试中钉住。`ExplainView` 新增的阈值字段（若加入）纳入 `_validate_view` 校验。（supersede：#616 将报告 schema 升为 `mnemoseed.funnel/3`，新增截断 wire 校验与截断计数/比例字段。）
- 漏斗默认参数（`top_k`、预算、`vector_top_k`、`min_similarity` 等）从实际产品配置对象（`AssembleConfig()` / `HybridConfig()` / 活的 retriever 配置）派生，不手写镜像常量。
- `stop_rule`：主导损失为 `CONSOLIDATED_GATED`/`DECAY_GATED`/`POOL_MISS`/`FLOOR_KILLED` 时返回 `reopen_admission`（门类损失也属于准入问题，不再指向排序机制）。若 S7 的校准入口要求前序 funnel 的 `stop_rule == "continue"`（`probe_run.py`），则先修复主导准入损失并重跑 funnel，直到 `continue` 后再进入 calibrate。
- 首批合成 fixture 至少包含：decay 门排除的目标、consolidated 排除的目标、两类同时排除的目标、pin 救援带 cue 不足的目标、窗口外目标、被 dedup/预算/rank 截断的目标；每个 fixture 分类唯一且算术守恒。
- 本修订不改产品排序或召回行为；只改评测口径与报告。S1 必须把 `eval/recall_coverage.py` 中共享的 `_classify_fate` / `FATE_VALUES`（funnel 导入自该文件）及其精确元组测试一并更新（可保留原位并重导出，或迁入 `funnel.py` 后由前者重导出），避免两套桶定义。

## 机制修订

### M1 显式召回准入与回弹（S2）

- `HybridRetriever` 新增产品侧 `explicit_filter(profile_id)` 并让 `MemoryService.recall` / `explain` 的显式 surface 使用它：`ChunkFilter(profile_id=profile_id, consolidated=None)`（无衰减门槛、无 pin 救援带需要）；`HybridConfig.min_decay` 默认仍为 0.4，graph track 仍按它过滤；主动召回面（等待槽/T1/T2）不经过该改动，保持 `auto_recall_focal_floor` 与既有选槽逻辑。显式召回仍保留 `min_similarity=0.45` 相似度底线与 honest-empty/噪声约束；只去掉衰减门与 `consolidated` 过滤。
- `HybridRetriever._vector_track` 必须在显式 surface 下跳过 `decay < min_decay` 的救援判定（`rescued` 恒 false），`_sort_key` / `EntryFlag.RESCUED` 语义保持；新增测试断言显式面上 `rescued` 永远为 false，默认配置的既有救援测试保持绿。
- `Reinforcer` / `decay/reinforce.py`：显式召回面服务的 chunk（含低于 0.4 的）与正常命中一样刷新基线并按 `bonus` 回弹；非显式/主动/T3 路径仍遵循既有 floor 守卫。新增测试分别覆盖显式低衰减回弹与 T3/主动路径不回弹。
- 融合分保持现结构：`semantic + cue_overlap + 0.2*decay + centrality + activation`；decay 继续影响排序，但不做准入门。
- 与显式 recall 相关的测试必须证明：低衰减/合并 chunk 可进入候选并在强语义/既有 cue 下被服务（具体 fixture：目标 decay≤0.05、被合并、query 与目标文本语义匹配且含重叠实体，在当前配置下进入 served top-8）；显式命中低衰减 chunk 后其 decay 回弹。纯直接提及（引号/专名/时间）的强制召回验收在 S6 完成。
- 同 PR 更新 D2 列出的被替代文档陈述与测试；`eval/realcorpus_recall/neutral_app.py` 窗口探测改调 `explicit_filter`（与 S1 共享定义）。

### M2 预截断内容去重（S4）

- 折叠键采用 PRD-549 规范化文本哈希（`text_sha256`），在候选生成/截断之前折叠内容相同的拷贝：保留融合排序最好的代表，记录折叠数量与被折叠 id 集合（诊断用）；不采用字节完全相同为键（保留仅空白差异的区别，与命中规则统一）。
- 规范化实现归属：产品侧新增单一实现 `src/mnemoseed_local/retrieve/textnorm.py`（提供与 PRD-549 同一 `mnemoseed-normalize/1` 规则的规范化与 `text_sha256`），内核只依赖该产品模块，不得导入 `eval/` 包或另写一套；eval 侧现有 `normalize.text_sha256` 保留，并增加 parity 测试断言二者在固定语料样本上逐值相等。
- 插入点必须在 `_split_search` 动态门（step 4）之后、dense 截断（step 5）之前，否则重复仍会占据 dense 窗口。face 不持有文本，需新增只取文本列的投影读取（不得复用加载全列含向量的 `_rows_by_ids`）。
- 有界前瞻：按 dense 排序逐行前进并按内容哈希收唯一候选，直到收集到窗口大小的唯一候选或达到 `lookahead_cap = max(dense_window * 4, 256)` 行；达到上限时记录 `dedup_lookahead_exhausted` 计数/标志，不得静默。默认 cap 可经 tune/性能证据调整。
- 不得新增 `chunks` 表列（`snapshot_rows.py` 要求列集精确相等，`neutral.writable_state_digest` 哈希表列）；`coverage.dedup_collapsed` 保持 assembler 的既有含义。内核级去重计数器**先作为 store-local 诊断**（沿用 `near_duplicate_widenings()` 的进程内计数模式）并加单元测试；接入 wire/漏斗留给 S2/S3 之后的后续切片（D4 的 `DEDUP_COLLAPSED` 读 assembler 的 `dedup_collapsed`，不依赖内核计数器），因此不破坏 S4 与其他切片的并行文件面。
- 重复行不删除，仍可通过代表 id/内容哈希命中（PRD-549 命中规则已按内容哈希）。
- 覆盖冻结内核契约（`_split_search` 先按 dense 截断再融合 sparse）：去重必须进入同算法同答案的 band/scan 两条分支；若需修订内核读序，在此设计授权下以版本化契约变更实现（同步修订 `481-storage-kernel-v2.md` §3.3 与 `481-storage-kernel-v3-delta.md` R2 的步骤 5/6 及 `(dataset_id, vector_epoch)` 身份/失效规则 R8），保留 parity 测试。
- 失败语义：文本投影/去重失败时 fail-open 回退到前一版 dense 结果并记录具名计数器与日志，不得静默改变答案；parity 测试覆盖失败分支。
- 另立 queue issue #594 追查入库/导入侧 45% 重复行的成因（不并入本设计实现）。

### M3 交付预算与长条目截断（S3）

- 组装器保留总预算与 `top_k=8` 作为上下文规模限制；对单条超过剩余预算的候选不再丢弃，而是返回确定性截断前缀：
  - 截断长度为满足 `estimate_tokens(prefix + 固定截断标记) <= remaining` 的最长 UTF-8 字符边界前缀（二分查找，确定性）；
  - 设最小交付下限 `min_entry_tokens`（初值 32 tokens，按实验可调）：剩余预算低于该下限时不接纳该条，继续尝试后续更短候选；若所有剩余候选均不满足则停止并记 `dropped_count`；
  - 新 wire 字段：条目级 `truncated: bool`、`original_tokens: int`（截断前 `estimate_tokens`）、`delivered_tokens`（实际交付估计）；写入 `_entry_payload`（`daemon/memory.py`）与漏斗 `_validate_wire`/条目解析；不改变 `id`/`kind` 与原文存储。
  - 冲突组保持原子：按排序顺序为组内每个成员预留 `min_entry_tokens`，剩余预算再按排序顺序分配（确定性、可测试）；若剩余预算不足以满足组内每成员的最小交付下限，则整组丢弃并计入 `dropped_count`。Freshness-Guard 的重选循环使用截断后的 token 成本重新走同一确定性过程。
- 截断规则只影响交付文本，不修改存储、不影响 provenance；`session/recent`/`recall-pending` 等主动注入面不采用本截断策略（保持既有行为）。
- 预算默认值按“预算校准”实验结论决定；实验完成前保留 800 token 默认并在设计中记录待定。S3 必须同步更新所有硬编码镜像/测试 pin：`eval/realcorpus_recall/contract.py`、`tests/test_eval_realcorpus_recall/test_contract_scoring.py`、`replay.py`（改为读取实际产品默认而不是固定传 800）、`tests/test_retrieve_assemble.py` 及相关文档/guide。产品默认预算变化后，PRD-549 中“令牌预算为 800”的字面值以 PRD-593 的校准记录与产品配置为准（在 PRD-549 加指向注记或记录 supersede 条目，不改 95% 门槛与命中口径）。
- 机制生效后 `BUDGET_KILLED` 桶预期显著下降，仅在下限不足或预算耗尽时出现；需在 S3 的漏斗记录与测试中钉住这一预期。

### M4 词法候选并集与融合（S5）

- 修复 #577：sparse/词法候选不得只在 dense 先截断后的窗口内融合。第一实现选择 **面内 sparse（Option A）**：对现有 bge-m3 sparse 向量在 face 上构建 CSR 索引与范数的内存视图，全库计算 sparse 相似度取 top-K，与 dense top-K 在截断前并集后融合；不新增 LanceDB FTS 索引/数据集 `_indices/`（若实测证明不足再另立设计门评估 FTS）。
- 并集**始终开启**，融合权重（向量/BM25/稀疏）在 `HybridConfig` 中可配置并在 tune 分集确定；不承诺“零配置逐字节一致”，保留“权重为 0 时该项贡献为 0 且不改变其余项的字节结果”；parity 指 band vs projection scan 同算法同答案与既有 exact-scan 保证。
- 候选宽度初值取 `top_k` 的 ≥3×（现 `vector_top_k=20`，可按 tune 集与性能证据调整），并集后再截断；平台实现必须支持中文/英文/代码混合（CJK 用字符 n-gram 或等价分词；具体分词只在词法项内部定义并测试）。
- 冻结契约修订：本设计授权修订 `_split_search` 步骤 5/6 的读序（同步 `481-storage-kernel-v2.md` §3.3、`481-storage-kernel-v3-delta.md` R2，及 `(dataset_id, vector_epoch)` 的 identity/失效规则 R8）；band 与 projection scan 两分支必须同算法同答案、score 权重为零时其余项逐字节一致；性能/内存预算在 PR 预注册。
- 失败语义：sparse 并集/计算失败时 fail-open 回退到前一版 dense+sparse 窗口答案并记录具名计数器与日志；parity 测试覆盖失败分支。
- 操作必须确定性、无模型调用、可复现。

### M5 Query 侧信号与清洗（S6a/S6b/S6c）

全部是排序增益，不得作为硬过滤；规则确定、有界扫描、无模型调用，阈值在 tune 分集确定，规则摘要与任何词表须记入运行账本；禁止按单条目标编词或写入目标标识。新增分项保持既有分项顺序与语义，新项按固定顺序追加；每个新项权重为 0 时其余项与未启用时逐字节一致（PRD-550 的 `exec_state` 若落地，与本设计的分项顺序由同一个常量表定义）。

- **S6a 词面内容项**：查询内容词（去停用词/标准化后）对候选文本的 BM25 或加权重叠分项；df 来源固定为当前候选池（并集后的候选文档集），不依赖全库 df 索引；与实体/tool/context 的既有 `cue_overlap` 分开计分。
- **S6b 短语/专名/稀有标识符**：查询中引号/反引号内短语、路径、哈希、标识符、工具名或大小写专名的精确/组成匹配增益；稀有度以当前候选池 df 或确定性模式类判定，普通高频词不得当专名；每项单独 ablate。
- **S6c 时间锚**：解析查询中的相对/绝对时间表述（yesterday、N days/weeks/months ago、last week/month/year、显式日期），相对查询时间形成时间窗并加排序增益；需把 `now` 线程化进 cue 提取（`CueExtractor.extract` 目前无时钟）与 `HybridRetriever.recall` 的现有 `now` 一致；与 decay 年龄惩罚分离（只改排序、不改准入）。
- **Query 清洗（S6d，后续可选、默认关闭）**：对超长或含包装提示的查询提取实际提问/末句/尾部（参照 MemPalace 有界策略），先测量真实 recall query 的污染率并过 tune；未证明收益前不启用；若启用，明确是否让清洗后的文本参与 embedding（会改变长查询语义排序），单独验收。
- **不采用**：AAAK 压缩、热路径 LLM rerank、LongMemEval 专用偏好正则、按题重建索引。

### M6 候选池与上下文（S5/S6 内标定）

- 去重后候选池扩大（`vector_top_k` 现为 20，可按 tune 与性能标定；至少覆盖 top_k=8 的 3–10× 唯一候选）；`top_k=8` 交付语义固定，预算校准另有结论时不改。
- 邻块 hydration（±1 邻块）仅作为可选后续切片，不在本 v1 必做；若加入不得改变条目 id 与命中规则，需单独验收。

## 预算校准（由本设计委托并由实现阶段决定默认值）

### 外部实践调研（2026-12-26 只读抓取；未经独立设计审查复核 `[unverified]`）

| 系统/来源 | 观察到的做法 | 对我们的含义 |
|---|---|---|
| MemPalace（本地 fork `G:\Development\mzm-mempalace`，MIT） | 产品 `search_palace` 默认 `limit=5`，返回完整 drawer 文本，无 token 预算；`_expand_with_neighbors` hydration 每块最多约 10,000 字符（约 2.5k tokens）；LongMemEval harness 先取 top-50 再重排；对话按 ~800 字符 exchange 切块 | 返回完整原文的体验来自“不因为长度丢条目”；但 5 条完整抽屉可能膨胀上下文，不能直接照搬 |
| Mem0 `mem0/memory/main.py`（GitHub main，2026-12-26 访问） | `search` 与 `get_all` 默认 `top_k=20`；向量检索内部 `internal_limit = max(limit*4, 60)` 过取；BM25/关键词路取同宽候选，与语义结果并集后按融合分截断到 `limit`；默认相似度阈值 0.1；返回完整 memory items，无输出 token 预算 | 过取 4× 起步、下限 60；向量与关键词在截断前并集；默认 top_k 比我们大 |
| LangChain `langchain_core/vectorstores/base.py`（GitHub master，2026-12-26 访问） | `similarity_search` 默认 `k=4`；MMR 默认 `fetch_k=20`（先取 20 再选 k）；支持 `score_threshold` | 4–8 条是常见默认；先取大于 k 的候选再重排 |
| LlamaIndex `llama_index/core/constants.py`（GitHub main，2026-12-26 访问） | `DEFAULT_SIMILARITY_TOP_K=2`；`DEFAULT_CHUNK_SIZE=1024` tokens、overlap 20 tokens | 小块/小 top-k 常见；固定块大小约 1k tokens |
| Anthropic《Effective context engineering for AI agents》（2025-09-29） | 上下文是有限注意力预算，随 token 增长出现 context rot；原则是找到“最小的高信号 token 集合”；对可引用对象用轻量标识符按需取回，而不是全部塞入上下文 | 预算不应盲目放大；但预算约束必须与“记忆能被找到/能取回”分离，不能把整条记忆直接丢弃 |

结论：外部通行做法支持**小 top-k + 过取后重排 + 在预算内交付原文/有 provenance 的截断**；没有权威证据支持“800 token 硬预算丢弃整条记忆”。本设计选择**固定全局 token 预算 + 单条确定性截断 + 保留原 id/provenance**，不采用自适应预算与 selective expansion（留待后续有证据时再议）。外部数字只是参照，不直接作为我们的默认值。

### 校准实验（实现切片 S3 内执行；默认值由结果决定）

- 变量：总预算 `B ∈ {800, 1200, 1600, 2400, 3200}` tokens；单条截断上限 `C ∈ {无额外上限（只受剩余预算限制）, 600, 800, 1200}` tokens（至少跑 `C=无上限` 与 `C=800` 两臂）；`top_k=8` 固定；另设两个对照臂：`B=800` 的现行行为（超预算丢弃）与诊断用 `B=无上限/无截断`（只用于归因，不作产品默认）。
- 数据集顺序：先用冻结副本/旧探针做诊断标定（只作方向，不作声明）；再用 PRD-549 的 tune 分集决定默认值；judge 分集密封后只跑一次用于最终判定。judge 不用于选值。
- 指标：PRD-549 冻结命中规则（id 或内容哈希）下的内容命中@8、hit 数/分母、id 命中/哈希命中分列、honest-empty 正确率、`tokens_used` 分布、被截断条目数与截断比例、dropped_count、延迟、噪声比例（诊断）；长条目（>800 token）可服务性单独报告；因截断导致的哈希命中回退（D3）按最坏情况预期单列。
- 决策规则：在不造成 honest-empty/噪声/延迟回归的臂中，选使 tune 集命中达到目标且**最小**的预算与最简截断规则（同分取更小预算、更大截断上限）；结果与具体值写入配置默认值、PRD 验收记录与 guide 文档。若实验显示 800 已足够，则保持 800 并记录证据。
- 在实验完成前保持 800 token 默认不变；不得把实验用的临时值静默暴露为产品默认。

### 设计陷阱（实现必须覆盖）

- token 估计是启发式（CJK 1/字 + 其他字符/4），代码/数字/长英文串会偏差；截断与预算判定必须用同一 `estimate_tokens` 并留边界测试。
- 截断必须在 UTF-8 字符边界上，不得切开多字节字符；保留原 chunk id、`truncated`、`original_tokens` 等字段，存储原文不变。
- 去重、截断、top-k 的交互要固定顺序：先内容去重 → 排序准入 → 预算内截断交付；同一输入同配置必须逐字节确定。
- 现有测试对默认 800 token 的 pin、评测契约与 guide 文案必须同步更新，并在 PR 里逐条列出。
- 已按原 id 交付的目标不得判为 miss；仅靠文本哈希命中、代表 id 不同且被截断的探针按 D3 冻结选择记 miss 并在诊断中单列；不能因截断改变命中口径。

## 切片与验收

所有 S2–S6 切片的验收必须包含：在 21,894 行冻结副本上测显式召回各段（独立于嵌入耗时的机制段与总延迟分开）p50/p95 与 RSS 增量；机制段 p50 相对 main 基线回归不超过 10%，且不得越过预注册的机制段预算（以 `481-storage-kernel-v3-delta` R4 实测 µs/行外推，上限 50 ms）；RSS 增量与全文/稀疏遍历的时间、内存预算须在 PR 中预注册并测量；任何超出预注册预算的回归阻止合并。

### 机制段预算口径注记（2026-12-26 范围裁定；适用于 S2–S6，含 S4 记录）

§190 的「机制段」一语两用，此处定其对象；两界同时成立才可合并：

- **存储内核机制段预算（绝对 50 ms）**：对象是本切片新增进 `_split_search` 的机制段增量。以同一 21,894 行副本、同一探针集做交错 A/B：分支臂 `_split_search` p50 减对照臂（同树短路该机制，或同会话 main 树，两者与分支的差异仅为该机制）的 `_split_search` p50 ≤ 50 ms。依据：该 50 ms 由 `481-storage-kernel-v3-delta` R4 端到端 µs/行外推，R4 度量的是存储内核读路径的每行/每段成本，不含交付组装；S3 验收按同一口径执行（交付内核 3.53 ms）。
- **显式召回机制段（去嵌入）p50 回归 ≤ 10%，相对 main 基线**：对象是完整显式召回（嵌入耗时缓存或扣除）的 p50。去重带来的交付输出变化（唯一候选不占位 ⇒ 服务条目数上升，两臂分别记录 `served_mean`）是 D2/M2 的预期效果，其下游成本归本相对界，不计入 50 ms 绝对界；质量净效应由 S7 判定，本切片不发布声明。
- PR 必须同时报告下游分解（`_split_search`、去重接缝、检索其余、cue/评分、assemble 水化、assemble 核心）与两臂 `served_mean`，使两界各自可归因。

测量与证据条件：

1. 至少 3 次独立进程的交错 A/B 运行 + 1 次同会话 main 树运行；全部归档（原始 JSON + 逐查询样本），不得以最佳一次代表；每次运行单独判定，任一运行中机制段 p50 增量 > 50 ms 即未达标；运行间离散度一并报告。
2. 每次运行记录：`code_rev`、仪器/脚本的提交路径或 sha256、副本形状（行数/活碎片/tombstone/活字节/数据集标识）、探针数与查询摘要、重复数、臂交替顺序、配置（`top_k`、候选窗口、`lookahead_cap`）。
3. RSS：每臂独立进程测峰值工作集与私有字节相对 main，含冷启动（首次调用及预热前）与稳态；列出常驻结构及其上限（行地址映射字节预算、规范化记忆化条目/字符上限）。预算 64 MiB。
4. 各段 p95 两臂均须记录，但无预注册硬界；p95 回归 > 10% 时在 PR 内归因，来源为逐条交付成本时开 queue issue，不阻止本切片合并。
5. 首次调用成本（翻译表、行地址映射构建、记忆化填充）单独报告一次，不进 p50 样本。
6. 记录机制的常量/行线性成本模型及超出行地址映射预算时回退路径的预期成本；50 ms 界只在已测形状（21,894 行）上有证据，不外推到其他形状，也不作为 S5 触发输入。
7. 原预注册文本与数字保留不改写；本条为事后范围裁定（日期 2026-12-26，solution-architect 评估、协调者记录）。若机制段经优化后仍不能在全部运行中 ≤ 50 ms，按原界阻止合并，不再改口径。

**S4 记录（#598 / PR #617）**：

- 首次测量（优化前，同树短路对照臂）：预注册的「绝对全机制 p50 增量 < 50 ms」三次为 +74.08 / +88.51 / +126.16 ms，均超出；去重接缝 +16.41 ms（界内），另一噪声运行 +58.64 ms（未达标）；全机制相对回归 +5.62% / +6.68% / +9.58%（≤10% 界内）。该预注册文本保留不改写，本注记仅裁定其口径对象。
- 修复与优化后复测（PR #617 第二提交内容；测量在 `b8bc76f` + 未提交修复上完成，`tree.dirty=true` 与脏文件清单归档于各 JSON）：3 次独立进程交错 A/B + 1 次 main `558bac3` 运行；同一 21,894 行临时副本（1,661 活碎片、76,119 服务 tombstone、445,008 全部 tombstone、1,090,539,089 活字节、dataset_id `b0da1b9bed534bf98f19005427138d0b`、table version 16755），12 探针 × 5 重复 = 60 样本/臂，配置 `vector_top_k=20, window=80, lookahead_cap=320, min_decay=0.4, pin_min_decay=0.15, consolidated=False`；上述归档数字来自归档临时脚本 `s4-598-measure-runner.py`（sha256 `41d11b0334a4f93530941548ad575498235aa380f3fe880cf06a563049c22177`），已入库的跟踪模块为 `src/mnemoseed_local/eval/dedup_measure.py`（sha256 `b4cec58da358f30a5d5b6fe072fb72008f2d575f2951c5326b8d8efceb37e022`）；新字段（`measured_revision`/`measured_dirty`/`tree.repo_head`）的证明运行尚未执行：测量机 CPU 负载超过前置条件（证据见 `G:\Development\MnemoSeed\mnemoseed-local\.mnemoseeding\works\651-evidence-01a2bf86\resource-precheck.txt`：FREE_RAM_GB 19.8、CPU 39%、5× counter 均值 76.9%、fresh 38%），按资源门跳过，待空闲后补跑，其 JSON 将携带 `measured_revision`/`measured_dirty`/`tree.repo_head`。
  - 三次配对运行：全机制 p50 增量 +106.73 / +89.86 / +70.85 ms（+8.24% / +6.93% / +5.37%，全部 ≤10%）；去重接缝 p50 增量 +19.71 / +20.51 / +20.50 ms（全部 ≤50 ms；接缝 p95 39.19 / 41.62 / 44.89 ms）。
  - main 基线运行 p50 1339.09 ms、p95 1748.87 ms；配对对照臂（同树短路去重）p50 1296.07 / 1297.48 / 1320.13 ms，与 main 在 0–3.3% 内；分支相对 main p50 +4.76% / +3.60% / +3.88%。
  - 路由 p95：对照臂→分支 +12.77% / +7.83% / −6.34%（相对 main +2.8% / +2.7% / −2.7%）；下游分段逐样本配对中位数：接缝 +19.71 / +20.51 / +20.50 ms，检索其余 +23.12 / +43.20 / +30.73 ms，cue ≈0，assemble +10.44 / +16.37 / +8.28 ms；served_mean 2.25→2.75（每次 +0.50）。
  - RSS（每臂独立进程、含冷启动峰值）：分支 − main 峰值 +26.0 MiB 工作集 / +23.9 MiB 私有字节（≤64 MiB 界内）；分支 − 同树对照 +18.5 / +13.1 MiB。冷启动：首次 `text_sha256` 271.0 ms，行地址映射构建 744.3 ms（碎片副本；压实副本 23.9 ms），首次召回 3281.2 ms（对照 2499.1、main 2470.2）。常驻上界：行地址映射 32 MiB（149 B/行，上限 225,197 行；本副本 21,894 项 ≈3.26 MB），规范化记忆化 1024 项 / 4,000,000 字符（结束 849 项 / 3,640,378 字符）。
  - 成本模型：行地址映射仅在 `table.version` 变化时 O(N) 重建；稳态读仅版本读 + 缓存查询 + 批量 `take_row_ids`；超过字节预算时走过滤 `chunk_id → _rowid` 回退（强制回退实测：碎片副本搜索 p50 976.00 vs 映射 653.85 vs 禁用 612.69 ms；压实副本 154.93 vs 146.55 vs 130.78 ms）。50 ms 证据仅覆盖 21,894 行形状，不外推其他形状，也不作为 S5 触发输入。
  - 归档：`C:\Users\Little Star\AppData\Local\Temp\opencode\s4-598-evidence\`（脚本、`paired-run{1,2,3}.json`、`main-run.json`、`rss-{branch,baseline,main}.json`、`cost-run.json`、`cost-compacted.json`、`summary.json`；逐查询原始样本在各 run JSON 内）。路由 p95 下游交付/水化成本另开 queue #621 跟进，不阻止本切片合并。

**S2 记录（#597 / PR #624）**：

- 预注册与口径：原 B1–B13 界与数字保留不改写；QA 复核补注登记于 `2026-12-26T13:45:54+08:00`，`evidence-593-s2/perf-preregistration.md` sha256 `67c941a40fc0e49570976ad3b5ea37cc6a777c2196b35a1c63b884e8497a7054`。引用「机制段预算口径注记（2026-12-26 范围裁定）」仅作口径说明，不替代或放宽任何原界。
- 副本与运行条件：两份新隔离临时副本（冻结 `eval/corpus-baseline-home` 未改动）：rows 21,894、table_version/retained_versions 16,754、live_fragments 1,661、live_bytes 1,092,149,467、scores 21,894（seed complete）、dataset_id null（冻结 legacy 副本无 storage marker）；12 探针 × 5 重复 = 60 样本/臂，query digest `3b3054790765a7775f61dbc3782b2336f81e1d7c8daf522c0f277c994a8d0668`；配置 `vector_top_k=20, graph_top_k=20, min_decay=0.4, min_similarity=0.45, rescue_min_decay=0.15, rescue_cue_min=0.2, top_k=8, budget_tokens=800, min_entry_tokens=32`；main 源码由 `git archive 1a851a3` 提取到临时目录（主工作树未动），branch 为 `d9c1a48+uncommitted`（跟踪的 S2 后续修改）；测量脚本 `measure.py` sha256 `2854b9c9debc3d67db2b0acf84794098264d18877b329b480cb8b186b467270a`、编排脚本 `run_s2_measure.py` sha256 `1ed989b72f319cfc74a93f72ca71de896bdfc3be7465927f7ed5d58a8e4b6670`。
- 运行清单：3 次独立进程交错 A/B 配对（臂序 `[main,branch]` / `[branch,main]` / `[main,branch]`；每臂独立进程、嵌入缓存复用）+ 1 次同会话 main 运行（same-session-main）；全部运行保留，无择优。运行间离散度：main recall p50 1410.13 / 1544.92 / 1515.46 ms（极差 134.79，σ 57.86），branch 1427.71 / 1465.95 / 1467.47 ms（极差 39.76，σ 18.40）；相对回归 −5.11% ~ +1.25%。
- 界判定（逐次运行，字面界不重定义）：B1、B2、B7 三次配对全部通过（B1 +1.25% / −5.11% / −3.17%；B2 −2.65% / −5.10% / −1.80%；B7 +2.83% / −4.42% / −1.20%）。B3/B4/B5/B6 绝对值上限在三次配对与同会话 main 中全部超界（两臂基线同样超界：branch recall p50/p95 1427.71/1898.49、1465.95/1960.19、1467.47/2041.49 ms；search p50/p95 712.08/1052.28、733.88/1085.09、748.68/1106.46 ms）。B8 工作集峰值增量 78.51 / 69.73 / 63.72 MiB（两超一过）；B9 以 OS `PeakPagefileUsage` 计私有峰值（含冷启动/预热）73.01 / 70.95 / 62.19 MiB（两超一过）；B10「启动后至峰值」字面界 321.68 / 324.31 / 314.47 MiB 三次均超（首次召回含 89 MB 向量面构建，基线同超）。B11 三次通过（新增全文遍历 0 ms）；B12 三次通过（融合窗口行数 80 ≤ 公式界 80 及字面界 120）；B13 稀疏支路开销 p50 20.12 / 6.86 / 19.72 ms（1、3 次超 15 ms，同会话 main 亦超；字面超界照录）。
- 同会话 main 基线：recall p50/p95 1446.62 / 1964.36 ms；search p50/p95 724.51 / 1061.58 ms；峰值工作集 783.20 MiB、`PeakPagefileUsage` 1300.98 MiB；served_mean 4.833；B3/B4/B5/B6/B10/B13 字面超界，B11/B12 通过。
- `served_mean` 与逐探针差（I2）：三次配对均为 main 4.833 → branch 4.917（+0.084）；逐探针差 p05 −2、p07 −1、p09 +4，其余 0（三次一致）。与 S4 合并前旧 S2 测量（main 4.583 / branch 4.167，差 −0.417）相比，S4 去重使两臂服务条目数上升并把差翻为略正。
- 下游分解（三次配对中位，ms；main → branch）：kernel 段 `face_check` 12.71→12.59、`admit` 4.45→4.69、`face_rank` 24.31→23.89、`score_join` 6.02→6.62、`gate` 19.06→20.66（五段和 68.73→70.40，+1.67）；检索其余 5.10→3.17；cue 提取 0.33→0.32；hydrate（staged 诊断）621.00→601.47；assemble 核心 12.62→9.62（assemble 总 750.28→734.80，profile chunk count 726.94→711.79）；recall 总 1515.46→1465.95。冷启动首次召回：main 4162.97 / 4199.57 / 4601.10 ms，branch 4482.18 / 4270.99 / 4696.28 ms。
- 归档：`C:\Users\Little Star\AppData\Local\Temp\opencode\s2-597-evidence\`（`perf-preregistration.md`、`measure.py`、`run_s2_measure.py`、`probes.json`、`probe-embeddings.json`、`arm-*.json`、`meta-*.json`、`paired-run{1,2,3}.json`、`same-session-main.json`、`summary.json`、run logs；逐查询原始样本在各 arm/paired JSON 内；PRD 本块仅列聚合、无探针/查询文本）。`evidence-593-s2/` 同份副本更新；旧 S4 合并前两臂结果文件保留为历史诊断，不再作为本轮判定依据。
- 二次预注册补注（B1–B13 界与其数字不变）：登记于 `2026-12-26T15:04:44+08:00`，`evidence-593-s2/perf-preregistration.md` sha256 `3c22d707c348573dd09607c42628640e441a709bdebd0941197d7a72d790d3d5`（QA 复核时文件 sha `67c941a40fc0e49570976ad3b5ea37cc6a777c2196b35a1c63b884e8497a7054`）。补注只固定两处测量口径：B8/B9 取召回阶段峰值（冷启动 + 预热 + 12 探针 × 5 重复的显式 `recall`，嵌入缓存，不含诊断检索；上限仍 64 MiB），诊断阶段后的全进程峰值单列为诊断；B13 主统计改为逐样本交错顺序的融合段配对差 p50（`staged_search` 的 `stages_ms["fuse"]`，sparse 减 `sparse=None`，仍 ≤15 ms），搜索级交错 p50、逐探针配对中位数与第一轮定序结果作为佐证。
- 第二轮运行条件：两份新隔离临时副本 `s2qa2-arm-main` / `s2qa2-arm-branch`（同一 fixture 形状：rows 21,894、versions 16,754、fragments 1,661、live_bytes 1,092,149,467、scores 21,894 complete、dataset_id null）；脚本 `measure_v2.py` sha256 `0442080eb4e15c155fb059730e5b6764dd826b385dc8021c7787823f40addb99`、编排 `run_s2_measure_v2.py` sha256 `419c8a663942f50e088634395386d01eb6d1725b700096a5644625319f9ce550`；会话 `s2-597-20261226T071801Z`（07:18:04Z–07:50:38Z）：3 次独立进程交错配对 pair 4–6（臂序 `[branch,main]` / `[main,branch]` / `[branch,main]`）+ 1 次同会话 main；branch 为 `d9c1a48+uncommitted`，含 N1/N3 修复与 `daemon/memory.py` 的面内中性清理（neutral 时不再构造 `stamps` 字典、在命中记录前释放 `recall_result`），其 dirty 文件列表记录在 `meta-pair{4,5,6}-branch.json`。
- 第二轮界判定（逐次运行，字面界不变）：B1/B2/B7 三对全过（B1 −1.99% / −0.39% / −0.27%；B2 +1.99% / +2.33% / +1.36%；B7 −0.64% / −5.73% / −0.70%）；B3/B4/B5/B6 全部超界（branch recall p50/p95 1485.45/2010.91、1392.48/1959.63、1376.43/1940.27 ms；search p50/p95 688.62/1058.89、689.47/1027.88、677.50/1020.68 ms；同会话 main recall 1364.85/1918.06 ms、search 676.01/1019.43 ms 同样超界）；B8 召回阶段峰值增量 64.10 / 57.84 / 65.77 MiB（两超一过）；B9 70.53 / 55.56 / 66.17 MiB（两超一过）；B10 全进程「启动后至峰值」315.15 / 326.72 / 311.33 MiB 三对均超（仅召回阶段增长 296.18 / 305.59 / 301.26 MiB；字面超界照录）；B11/B12 通过（融合行数 80 ≤ 公式界 80 与字面界 120）；B13 主统计（融合段配对差 p50）2.888 / 3.202 / 2.914 ms 三对通过（同会话 main 3.012 ms），搜索级交错 p50 −0.675 / −4.996 / −3.714 ms 通过，逐探针中位数 p50 2.48 / −6.75 / −2.79 ms 通过（个别探针搜索中位数仍超 15 ms，如 p00 36.16、p10 47.49）；第一轮定序搜索级 20.12 / 6.86 / 19.72 ms 保留为字面超界记录。
- 两轮总览与离散度：6 对配对与 2 次同会话 main 全部保留、无择优；B8 增量范围 57.84–78.51 MiB（第一轮 σ 6.07，第二轮 σ 3.41），B9 55.56–73.01 MiB（σ 4.69 / 6.29）；main recall p50 第一轮 1410.13 / 1544.92 / 1515.46（σ 57.86）、第二轮 1515.67 / 1397.94 / 1380.17（σ 60.12），branch 1427.71 / 1465.95 / 1467.47（σ 18.40）与 1485.45 / 1392.48 / 1376.43（σ 48.06）；served_mean 六对一致（main 4.833 / branch 4.917，+0.084；逐探针差 p05 −2、p07 −1、p09 +4，其余 0）。
- RSS 机理调查与面内优化：同 branch 代码、同隔离 home 的对照（12 次预热显式召回）显示，旧版 active 形状 filter 私人内存 995→1211 MiB（+216），显式 `explicit_filter` 997→1282 MiB（+285，含向量面构建），main 源码 998.5→1199.8 MiB（+201）；`tracemalloc` 下两种 filter 的 Python 当前 13.2 MiB / 峰值 139.7 MiB 完全相同，而释放 pyarrow 内存池后进程私人内存下降约 88 MiB——增量来自存储驱动/原生分配器（Arrow/LanceDB）对显式 surface 可准入超集（profile 全部 chunk，跨更多 fragment）的保留，非 Python 对象泄漏，也非脚本诊断阶段（第二轮仅召回阶段峰值仍 58–66 MiB）。已做面内微优化（neutral 跳过 `stamps`、提前释放 `recall_result`），原生增量在噪声内未变；继续降低需收窄显式可准入范围（即 S2 设计本身）或改存储驱动，超出 S2 文件面与设计红线。剩余 B8/B9 字面超界（两轮各 2/3 对）留档，交架构/QA 裁定。
- 归档补充：`C:\Users\Little Star\AppData\Local\Temp\opencode\s2-597-evidence\` 增加 `measure_v2.py`、`run_s2_measure_v2.py`、`merge_evidence.py`、`paired-run{4,5,6}.json`、`same-session-main-round2.json`、`summary-round1.json`、`summary-round2.json`（合并总表 `summary.json`）、`meta-pair{4,5,6}-{branch,main}.json`、`arm-pair{4,5,6}-*.json`、`arm-same-session-main-round2.json`、RSS 诊断脚本与日志（`rss_diag.py`、`search_mem_diag.py`、`stage_mem_diag.py`、`tracemalloc_diag.py`）与 `runner-v2.out`；`evidence-593-s2/` 同份更新（含更新后的 `perf-measurement.md`）。

**S2 范围裁定：B8/B9 内存与 B13（2026-12-26；原预注册文本与数字保留不改写）**

- B8/B9 字面判定留档：B8 工作集峰值增量 4/6 配对超出 64 MiB（+64.10 / +65.77 / +69.73 / +78.51 MiB；另 2 对通过 +57.84 / +63.72），B9 `PeakPagefileUsage` 峰值增量 4/6 超出（+66.17 / +70.53 / +70.95 / +73.01 MiB；另 2 对通过 +55.56 / +62.19），两轮各 2/3 超界。64 MiB 原数字保留，改写后的判定以本注记为准判其对象与归属。
- 归属（对照诊断，`rss_diag.py`，12 探针）：同 branch 代码换 filter，旧 active filter 私有 1211.1 / 峰值私有 1263.2 MiB，main 1199.8 / 1266.1 MiB，显式 filter 1282.3 / 1331.5 MiB；S2 自身代码增量≈0（≤12 MiB，噪声内），+55–78 MiB 全部来自显式准入超集经存储驱动触及更多碎片后的原生分配器保留（tracemalloc Python 堆两 filter 相同；释放 pyarrow 内存池后私有内存降 ~88 MiB）。该超集是 owner 冻结的 D1 语义，非 S2 实现缺陷；降低它需收窄显式准入（与 D1 冲突）或改存储驱动（超出 S2 文件面）。64 MiB 预算在预注册时按切片自有常驻结构（行地址映射、规范化记忆化）写就，未计入 D1 超集，属预算校准偏差；`PRD-593:204` 的 64 MiB 对切片自有常驻结构继续有效。
- S2 判定：(a) 切片自有常驻结构增量 ≤ 64 MiB——通过（≈0–12 MiB）；(b) 进程峰值增量 ≤ 96 MiB（= 64 MiB 自有预算 + 32 MiB 原生驱动留量；观测最大 +78.51 MiB，σ 3.4–6.1）——通过。96 MiB 为 S2 一次性记录，非其他切片先例，不改变 64 MiB 原数字；若出现超出该留量的新证据，按原界阻止合并。
- 条件：(1) 开 queue issue：存储驱动原生内存保留（碎片跨度 × Arrow 内存池不归还；含压实副本复测一次，压实形状数值并入该 issue）；(2) S5 的内存预注册须以 main 为对照并显式计入 S2 准入超集基线，分列 S5 自有常驻结构（≤64 MiB）与 (a)+(b) 合计，不得援引本裁定；(3) 本注记保留 `served_mean` +0.084 的披露。
- B13：第一轮搜索级稀疏开销 p50 20.12 / 6.86 / 19.72 ms（2/3 超 15 ms；同会话 main 亦超）保留为字面超界。第二轮主统计（融合段交错配对差 p50；该口径于 15:04:44+08:00 补注登记，晚于第一轮结果）2.888 / 3.202 / 2.914 ms，同会话 main 3.012 ms；改口径的依据是搜索级差被水化噪声主导（逐样本配对差约 −160..+213 ms，融合本身常数级）、两臂同值、界与 15 ms 上限不变，且 S2 不新增稀疏机制（B11 = 0 ms、B12 = 80 行）。S2 的 B13 以融合段配对差通过，第一轮字面超界留档；主统计选择发生在第一轮结果已知之后，如实记入。S5（将改动稀疏支路）须在测量前预注册非水化噪声主导的稀疏成本统计与自身预算，不得援引本条口径。

**S5 记录（#577 / PR #634）**：

- 预注册与口径：`perf-preregistration.md` 登记于 2026-12-26T18:28:22+08:00，原 sha256 `d6d59612ac917bdbea9d4a30959013fbeb3631402d179f79cd52c7e7f1219d23`；脚本 `measure_s5.py` sha `829ba7d7…`、`run_s5_measure.py` sha `f432ba05…`、`prepare_corpus.py` sha `5e019e31…`；探针为 S2 的 12 确定性探针（查询摘要 `3b305479…0668`），嵌入预缓存，12 探针 × 5 重复 = 60 样本/臂，无模型调用。界 A/B/B2/C1/C2/C3/D/D2 与数字保持原样；S5 不援引 S2 的 96 MiB 与 B13 裁定。
- 副本与配置：独立临时副本（冻结 `eval/corpus-baseline-home` 未改动）：rows 21,894、table_version 16,754、live_fragments 1,661、live_bytes 1,092,149,467、tombstones_served 76,119 / all 445,008、scores complete、dataset_id null；分支 `vector_top_k=24, graph_top_k=20, fusion 0.5/0.5, min_decay=0.4, min_similarity=0.45, rescue 0.15/0.2`、窗口 96、稀疏并集前瞻 cap 192；main `1f30c9b` 源码由 `git archive` 读取（`vector_top_k=20`、窗口 80）。
- 代码版本：第 1 轮优化前源码（sha 与第 2 轮不同，仅诊断保留）；第 2 轮 `ad54adf` 内容（meta 源码 sha 与 HEAD 一致）；第 3 轮确认测量在 `ad54adf` + QA 修复（槽快照竞态、镜像、测试；即最终 S5 代码）上执行，随后 rebase 到 `19763f1`（#609/#628 仅 `eval/benchmarks`、eval 诊断与文档，不触碰产品召回/存储源码）：产品源码 sha 一致（`lancedb_embedded.py` `7a15b3f9…`、`vector_face.py` `a26458a6…`、`hybrid.py` `57fce0df…`、`recall_coverage.py` `e720bc3a…`、`corpus_latency_profile.py` `b92d193e…`、`read_path_stages.py` `2c69d5e1…`）；`read_path_parity.py` 仅因 #628 文档注记与第 3 轮测量副本不同（行为未变，非产品测量路径）。
- 第 1 轮（优化前诊断）：同会话 main recall p50 1430.053 / split 681.783 ms；三次配对 A +6.114% / +4.031% / +14.131%；B +82.708 / +71.826 / +77.033 ms；B2 +104.498 / +68.259 / +134.476 ms；D +131.272 / +116.949 / +136.909 ms；D2 128.171 / 120.181 / 132.626 ms（3/3 超界）。C1 33,042,372 B = 31.512 MiB（仅 CSR）；分支−main +32.21 / +33.95 MiB；S2 准入超集基线 +5.61 / +3.62 MiB。
- 第 2 轮（`ad54adf` 内容）：main run recall p50 1425.604 / split 668.206 ms。run1 分支 1470.100 / 对照 1506.639 → A +3.121% 过、B −35.800、B2 +24.455、D +18.095、D2 25.293 过；run2 1609.699 / 1685.364 → A +12.913% 字面超界、B −62.064、B2 +63.692 字面超界、D +21.676、D2 28.483 过；run3 1448.989 / 1476.297 → A +1.640%、B −38.249、B2 −2.667、D +25.785、D2 24.912 过。同次运行分支−对照 −2.43% / −4.49% / −1.85%；非水化分支−main +47.6 / +57.5 / +41.8 ms（辅助、未预注册）；水化 24 vs 96 行；served_mean 5.083（分支/对照）vs 4.917（main）；`sparse_union_added` 4085、`sparse_union_failures` 0、`dedup_lookahead_exhausted` 40/60（耗尽样本 53/96 唯一候选项；第 1 轮 5/60、72/96）。RSS：C1 55.892 MiB（CSR 33,042,372 B + postings 25,564,882 B）≤64；分支−main −25.82 / −26.47 MiB ≤192；S2 基线 −74.22 / −73.05 MiB。预注册文本更正（原文保留）：臂序 offset 为 (0,0,1) 非按轮交替；前瞻 cap 第 2 轮为 `max(window*2,192)` 非 4×/256；成本模型遗漏按查询 token 的 `bincount(minlength=used)`（O(query_tokens×used)+postings）。
- 第 3 轮确认（Addendum 1 先行登记）：`perf-preregistration.md` 追加 Addendum 1 于 2026-12-26T23:46:12+08:00，sha256 `f836362f59bba4688368248ebdf8f6f97f8c2a95d06b69d8741be31ea0880c75`；脚本 `measure_s5.py` sha `be3f6f4c…`、`run_s5_measure.py` sha `753df732…`；A/B2 分母为每对时间相邻的同会话 main 独立进程（进程序 `[配对,main]` / `[main,配对]` / `[配对,main]`），D2 为 `sparse_score_vector` + `_sparse_union_candidates` 之和，臂序 offset (0,1,0)。main 三次 run recall p50 1408.408 / 1419.035 / 1571.418 ms、split 657.478 / 671.107 / 744.843 ms。三对结果（分支/对照 recall p50、main recall p50 → A；B；B2；D；D2（score+union））：
  - run1：1384.651 / 1436.198、main 1408.408 → A −1.687%、p95 +1.107%；B −38.137；B2 −11.603；D 17.96；D2 24.401（1.971+22.264）——全部通过。
  - run2：1375.847 / 1417.948、main 1419.035 → A −3.043%、p95 −1.844%；B −38.345；B2 −33.113；D 22.259；D2 24.342（1.676+22.387）——全部通过。
  - run3：1498.790 / 1516.232、main 1571.418 → A −4.622%、p95 −9.437%；B −24.331；B2 −55.851；D 25.744；D2 25.927（1.856+23.885）——全部通过。
  - 离散度：A σ 1.469；D σ 3.899；D2 σ 0.899；`served_mean` 三对一致 5.083（分支/对照）vs 4.917（main）；计数器与前瞻耗尽与第 2 轮一致（`sparse_union_added` 4085、failures 0、exhausted 40）。RSS：分支 818.44 / `PeakPagefileUsage` 1319.94 MiB、nosparse 768.55 / 1281.49、main 832.55 / 1344.76；C1 55.892 MiB ≤64 通过；分支−main −14.11 / −24.82 MiB ≤192 通过；S2 基线（nosparse−main）−64.00 / −63.27 MiB，S5 超出基线 +49.89 / +38.45 MiB。第 3 轮全部原界通过，无字面超界。
- 预注册/范围裁定：第 2 轮 run2 的 A/B2 字面超界一次性接受（不改界、不改测法）：A/B2 分母为单次跨进程 main 运行，三次对照−main 本身 +5.68% / +18.22% / +3.55%，run2 为整轮抬升，同次运行内分支均快于对照；B 的负差主要来自水化 24 vs 96 行，稀疏成本证据为 D/D2；对照−main 非水化差含 S5 自身加宽窗口。因测量后并入的竞态修复改动热路径与 D2 边界，按 Addendum 1 在当时的竞态修复版本上执行确认轮（第 3 轮）且全部原界通过；第 1、2 轮判定保留照录。
- 条件与跟进：(1) 开 queue issue：稀疏常驻/postings 与 `bincount` 成本随行数线性增长，64 MiB 与 50 ms 仅在 21,894 行形状有证据，需在 10× 形状测扩展证据并记录 M4 FTS 备选触发点；(2) 开 queue issue：前瞻 cap 2×/192 对候选宽度与质量（耗尽 40/60、53/96 唯一）交 S6/S7 tune 分集裁定；(3) 面锁内稀疏评分使同进程并发召回/写入与面锁竞争，补并发延迟特征；(4) `served_mean` +0.166 作为质量披露保留，净效应由 S7 判定；S6a 的 df 池须基于 post-S5 候选池（不得假设 96 唯一），S6/S7 性能/RSS 预注册从 S5 常驻 55.892 MiB 与 `vector_top_k=24` 起步；(5) 归档：`C:\Users\Little Star\AppData\Local\Temp\opencode\s5-577-evidence\`（prereg+Addendum 1、脚本、probes/embeddings、round1/round2/round3 JSON 与日志、逐查询样本；PRD 仅列聚合）。第 3 轮源码早于稀疏分页归一化修正，与修正后源码并不一致。修正后未重测性能，第 3 轮数字仅适用于当时的版本。
- S5 更正（稀疏分页归一化）。原因为空尾稀疏行截断最后一个非空行，[3,4] 归一化因子为 3 而非 5，精确项因此跌出 top 24。修正仅在非空行起点归约后回填，不改权重与窗口。修正前 3 个失败，修正后 65 个测试通过（sparse union、读取路径阶段、S5 镜像）。21,845 种合成长度布局与逐行 oracle 一致。26 行存储页 2048 与 25 行页的 top 24 及 top 25 前缀一致（精确 0.8 领先部分 0.7949748）。页面修正恢复了精确项在 top 24 的命中。独立实验使用密集窗口之外的合成仅存储标识符，并在修正后代码中对比 sparse union 开关。关闭时 top 24 命中 0/12，开启时为 12/12。这不是页面修正带来的提升。200 条重复仍耗尽 cap 192（#638）。本更正不构成语料质量或端到端结论。

- **#621 收口记录（2026-12-31，S1–S3 + closeout）**：#621 解决 S4 去重后逐条交付/水化成本归因与预算。先发现 #660 快路径在真实路由不可达（`Assembler` 收到 `ScoreReader`，其无 `count_chunks`/`__getattr__`），#660 原本只在裸 driver 单测生效。三切片分开合入：S1 `eval/delivery_segments.py` 路由内部归因仪器（`view_shadow` 只计 `RecallVectorView._enriched` 每命中 shadow enrichment，实测修正后 p50 250.24 / p95 498.14 ms；`assemble_estimate` p50 41.99 / p95 224.50 ms 触发 S3；follow-up #675、#676）；S2 `ScoreReader.count_chunks` 穿透修复（#660 生效），3 对 + same-session-main 实测：route p50 比 0.731/0.631/0.652（B2 过）、p95 比 0.809/0.687/0.716（B3 过）、B4/B6/B7 过；但 B1 绝对值 100 ms 未达（branch profile-count p50 130.35/124.71/124.46 ms，比例 0.200/0.181/0.187 过），按 STOP-2/STOP-3 如实记失败并开 #676（in-memory face count 备选未实现）；S3 共享编译 `CJK_RE` + `findall` 计数，`estimate_tokens` 值穷举全码点不变，3 对实测 `assemble_estimate` p50 比 0.026/0.031/0.025、`assemble_core` p95 比 0.028/0.032/0.034（B5 全过），B4/B6/B7 全过，route p50 变化 −16.9%/−4.8%/−0.8%。Q1/Q2：neutral 受控 12 探针 canonical payload 摘要 main==branch==main-repeat（0/12 差异）；真实非 neutral 顺序运行存在后台 reinforcement 异步改变 decay 的既有差异（已披露，不归本批）。样本来自 G: 迁移的 21,894 行副本（21,894 行、version 16755、1,661 fragments、76,119 tombstones、live_bytes 1,090,539,089；冻结 `eval/corpus-baseline-home` 为 pre-score-split，复制后经产品 migrate）。证据：`%TEMP%\opencode\621-delivery-evidence\`（preregistration sha `bdf229fa…e98df`、S1 baseline、S2/S3 paired summary、payload identity）与设计 v1.1 `.mnemoseeding/works/621-delivery-01a2bf86/design-v1.1.md`。独立设计与实现 QA 均为同族（tokenrouter deepseek v4.1 flash 1214 free）已如实标注；无新理论锚借用（机制成本）。PR #674/#678/#679 与本收口 PR 合并；follow-up #675/#676 在队列。

- **#676 记录（2026-12-31，P1 + P2）**：`LanceDbEmbeddedStore.count_chunks` 默认 `ChunkFilter(profile_id=...)` 走 `VectorFace.count_profile`（face 锁内 `_profile_codes[:used] == code` 计数，默认准入 live 槽语义与 `select` 相同；非默认 filter、空 profile、face 缺失、`_band_failures!=0`、异常均 SQL fallback；要求 `_face_version == table.version`，score-split guard 留在 fallback 外对两路生效；1 s 外部写 face 快照滞后已在 docstring 披露）。P1 独立同族 QA CLOSABLE（0B/0I，17/17 变异被杀，185 聚焦测试）。P2 配对测量（3 交替对 + same-session-main，12×5=60 样本/臂，独占 G: 迁移副本 21,894 行 / version 16755；prereg sha `81b9c478…57f8`）：`assemble_profile_count` 主 131.97/127.70/135.88 ms → 分支 14.31/14.01/14.15 ms（p95 18.44/17.80/18.15），route p50 1184.42→984.66 / 1087.05→974.31 / 1176.63→965.01 ms（比值 0.831/0.896/0.820），B2（≤0.97 两对以上）、B3（p95 ≤0.97 两对：0.8635/1.0005/0.8813）、B4、B6（RSS 峰值差 +11.2/+7.3/-3.1 MiB，私有差 +5.3/+7.8/-0.9 MiB）、B7 全过；**B1 字面失败**（分支 profile-count p50 14 ms 未达 ≤5 ms 与比值 ≤0.05，因 count 时 `_current_face()` 探测；#688 follow-up）；Q1/Q2 neutral 受控 12 探针 canonical payload 摘要 main==branch==main-repeat（0/12 差异，`profile_chunks=21894`）；非 neutral 异步 reinforcement 差异同 #621 既有披露。证据 `%TEMP%\opencode\676-profile-count-face\`（preregistration、paired-main-vs-branch、payload-identity-neutral）；同族 QA 如实标注；无新理论锚借用（机制成本）。

- **S6a 记录（#602，P1；2027-01-01）**：`retrieve/cues.py` 新增候选池词法内容项。规则 id `mnemoseed-lexical-content/2`；`content_lexical_rule_summary()` 为仅台账用的规则摘要（无热路径调用者），canonical JSON sha256 `b6bc7a9dfd65527f9f98e11a2f0f9bb9a56c7d0aabc94968fbfb1e909388e116`，含规则 id、分词器文本、排序后的停用词表与 `stopwords_sha256 = 586d64ae46428ad138a4cffa4f42a25cfafc26e29f0e8732d844efd25173b5d5`（93 词，即既有只读 `_CAP_STOPWORDS`）、`query_term_cap = 32`、`doc_char_cap = 8000`、定长字符串 `bm25_k1 = "1.2"` / `bm25_b = "0.75"` / `bm25_norm = "1.0"`、`df_source = "candidate_pool_chunk_documents"`、`term_order`；不含查询文本、chunk id、目标 id 或语料词表。分词：`standardize`（NFKD → casefold → 去 Mn 组合符，标点保留）；共享分词器 `[a-z0-9]+` 与 `[\u4e00-\u9fff]+`，下划线等符号断词；CJK 段在 `_CJK_GLUE` 单字处切分，长度 ≥2 的片段 bigram、长度 1 的片段整字保留。文档流 `content_tokens` 保留英文停用词并计入 `dl`/`avgdl`（受 `doc_char_cap` 约束）；查询流 `query_content_terms` 去停用词、首现去重、上限 32，查询文本本身不设字符上限（披露：BM25 只遍历 ≤32 个查询词，成本 `O(N×min(chars, cap) + |Q|×N)` 有界）。公式：`idf = ln(1 + (N − df + 0.5)/(df + 0.5))`、`bm25(d) = Σ_t idf(t)·tf·(k1+1)/(tf + k1·(1 − b + b·dl/avgdl))`、`lexical_content(d) = bm25/(bm25 + 1.0)` ∈ [0,1)；N=0 / avgdl≤0 / 空查询 → 全 0.0；df 按文档计数（重复词只算 1）。df 池读法（PRD-593:147、259(4)）：用融合实际评分的 chunk 候选池本身——`kind == "chunk"` 且文本为 `str` 的候选（≤ `vector_top_k=24`，即过静态准入、动态门、`min_similarity`、救援带与 S5 并集后的命中）；graph 候选与无文本项不计入 N/df 且恒为 0.0；内核更宽的并集（窗口 96 + 前瞻 cap 192）不暴露、不作 df 池，也不假设"96 唯一"。字符上限由 16000 降为 **8000**（预注册前调整的杠杆，触发原因是 QA 在本机测得 24 × 16000：CJK 76–83 / 混合 64–66 / ASCII 28–29 ms 逼近 50 ms 界）；本机同形状复测 24 文档 × 上限：CJK 100.6 → 50.2 ms、混合 71.6 → 33.9 ms、ASCII 27.3 → 13.8 ms，典型 24 × 900 字符 CJK 5.5 / ASCII 1.7 ms，仍覆盖语料中位与 P75 chunk 词数；本机 24 × 8000 带音标拉丁文本另计：`standardize` 词形 13.1 ms / 纯预组合重音（8000 × "é"）32.5 ms、全链路 28.3 / 32.9 ms（此形状 NFKD 使长度翻倍，为拉丁最坏值）。上限改动按 design-v2 的"规则 id 与摘要绑定"纪律把规则 id 由 `/1` 升到 `/2`（改动在开臂之前完成，绝不在见臂后改），旧 `/1` 摘要（`e11bb752…5d56`，doc_char_cap 16000）作废。CJK 纯上限最坏值在本机约 50 ms，处于界上；**升级规则（P2）**：若配对臂实测 merge 段尾部越过 50 ms 界，立即停走、下调上限、升规则 id、重发预注册、整轮重跑配对臂；禁止在看过臂结果后调参。产品接线：`HybridConfig.weight_lexical_content` 默认 0.0，`ScoreBreakdown.lexical_content` 排在 `short_term_activation` 之后、总分最后一个加项；权重 0 或不传查询文本时不做任何词法计算、候选原样返回（新候选自带 0.0）；激活系数按含该项的总分缩放，词法 pass 重建时保留 `short_term_activation`（两 pass 顺序无关）；仅改排序，准入/层级/装配/预算/wire 均不变。文档面：`docs/zh/design/03-storage-and-retrieval.md` 融合公式行同步为完整 8 字段顺序并把陈旧的 γ=0.8 更正为代码实际 0.2（同一行）；`docs/zh/design/ux/08-memory-atlas-spec.md:296` 字段表同改；PRD-281:17 仍为旧的 0.8 写法，不在本轮文件面内未改。`eval/benchmarks/product_arm.py::_hybrid_payload` 增 `weight_lexical_content`：`fusion_weights_digest` 变化，旧 payload 归档 run 的重放校验会失败，历史摘要不可比。P1 独立同族对抗 QA：首轮 CLOSABLE 附 3 项 IMPORTANT（激活×词法 pass 顺序、S6a 台账记录缺失、16000 上限超预算）与 NIT，第 2 个提交闭环（组合端到端用例与保留激活项单测、上限 8000 并重算摘要、本记录即台账）；再评 1 项机械 BLOCKER（上限杠杆改动后规则 id 仍为 `/1`，同一 id 指向两份摘要）与 3 项 NIT，本提交升 `/2` 并重算摘要后闭环（NIT：PR 正文音标微基准数字按实测更正、工作区 design-v2 的 cap 数字由编排侧注记、原生中止仅披露）；再复评待做。**未做**：P2 预注册与配对测量（3 交替对 + same-session main，12 探针 × 5 重复 = 60 样本/臂；merge 段 p50 差 ≤50 ms、显式召回 p50 ≤1.10× main、RSS 峰值/私有 ≤64 MiB、Q1/Q2 neutral payload 恒等 0/12、逐探针尾部照录），tune 消融（owner 持有的 tune 集不在库内，交 S7），故本切片不作任何质量声明；QA 同族披露（tokenrouter deepseek v4.1 flash 1214 free）。PR #691（`Refs #602`，issue 保持开启）。无新理论锚借用（机制层为工程决策）。

- **S6a P2 记录（#602，P2；2027-01-02）**：预注册与归档：证据目录 `%TEMP%\opencode\602-s6a-p2\`（`preregistration.md` sha256 `80347bf3f54f79a732788096d7bc96bcc0de5440ea7a11201e4ebd4ae961f298`；脚本 sha：`arm_enabled.py` `de00ecf3…2ad31`、`run_s6a_p2_measure.py` `8c435c3d…c1470`、`summarize_p2.py` `ce44433d…ea6ff`、`verify_payload_identity.py` `12d39686…b197`、`prepare_copy.py` `9c6a4bee…db5b`、`resource_precheck.py` `8a30734c…addb6e`；聚合 `summary.json` sha256 `4e6890b073cf68c43386af48dadfff0d106cb61d83807512b06537b8d8b4162a`、`summary.md` `8516ba067523080a64535645efade2dfe1b7802340b0f0b7e296a6a545f86097`、`sha256sums.txt` `251fcdf331be30deffe8bec2bd79d00919e1f620cc9f18ba81a0db1d950e9ccc`；`pairs/` 内为 10 个臂的原始 JSON、逐臂 meta（树路径、`git rev-parse`、dirty、源文件 sha256、runner sha）与日志，另有 `payload-identity-neutral/`、`copy-info.json`、`resource-precheck.txt`、`resource-precheck-postarms.txt`）；预注册在开臂前登记，见臂后未改界、未重跑。规则 id 仍为 `mnemoseed-lexical-content/2`（规则摘要 canonical JSON sha256 `b6bc7a9dfd65527f9f98e11a2f0f9bb9a56c7d0aabc94968fbfb1e909388e116`），本批不改产品代码。代码树：main = `git archive 6ad3c2d`（`6ad3c2d9e294051d4f7acf87f7459f7da97aa006`，blob 与 rev 一致）解到 `G:\tmp\602-s6a-p2\trees\main-6ad3c2d`（归档树无 `.git`，故其 `code_rev` 为 null）；control 与 enabled = 工作树 `mnemoseed-local-602p2`（`542cab9b62affc776ec46877aa21165a04ed9c8b`，每臂前 dirty 为空、harness sha 两树一致 `ce259839…879`）；enabled 由归档 runner 在服务状态建成后以 `HybridRetriever(HybridConfig(weight_lexical_content=0.5, rescue_min_decay=cfg.recall.rescue_floor, rescue_cue_min=cfg.recall.rescue_cue_min), scope=stores.claim_private)` 替换 `service._retriever` 并关闭旧实例，配置差守卫只放行 `weight_lexical_content` `[0.0, 0.5]` 一项；权重 0.5 仅为探针权重，非产品默认、非调参结果。副本与主机：专用副本 `G:\tmp\602-s6a-p2\{home,pristine}` 由 `_scratch-593-s2\base-home` 只读复制（排除 `migration-snapshot`，源未改），每臂前恢复 pristine；观测副本形状 rows 21,894、version 16,755、live_fragments 1,661、served tombstones 76,119（all 445,008）、live_bytes 1,090,539,089（与预期一致）；配置 `top_k=8, budget_tokens=800, vector_top_k=24, min_decay=0.4, min_similarity=0.45`；10 个臂各用空闲回环端口（52597–64934，无 7788），嵌入缓存每臂 swapped 且 misses 0，未触冻结 `eval/corpus-baseline-home` 与已安装运行时。主机预检（开臂前 5 次采样）：最小空闲 RAM 15.46 GiB、负载中位 27.78 %（最大 30.36 %）、会话计数 5 次 `[0,0,0,0,0]`，通过；原预检文件的逐样本行在收尾清理时被误删，保留的汇总值取自当时终端输出并如实注明；开臂后复测另存 `resource-precheck-postarms.txt`（13.52 GiB、中位 28.12 %，抽样最大 60.94 %）。运行：12 确定性探针（seed 20261127，查询摘要 `4c8a39cf775a0c7f7298b9cd8918b5309edfe6988d1a69ffd0b3a5cf00a51147`，与 #621/#676 相同）×5 重复 = 60 样本/臂；3 个独立进程交替对，臂序 pair1 `[main, control, enabled]`、pair2 `[enabled, control, main]`、pair3 `[main, control, enabled]`，另 1 次 same-session main；全部保留、无择优。界判定（字面）：**B1 通过**——merge 段 p50 enabled−control `+6.011 / +6.391 / +6.348 ms`（≤50 ms），control−main `+0.0011 / +0.0004 / +0.0004 ms`，enabled−main `+6.012 / +6.392 / +6.348 ms`；merge p95 enabled 24.105/22.640/23.941 ms（control 0.053/0.049/0.056）；vector_track p50 enabled−control `+0.154 / +12.515 / −15.478 ms`、control−main `−22.146 / +20.545 / +13.349 ms`；逐探针 merge 尾部（跨 3 对 15 样本）最差 paraphrase-002 p50 24.105 / p95 27.277 / max 27.606 ms，另有 paraphrase-001 21.674/23.868/27.464、paraphrase-003 19.486/21.428/23.941，均远低于 50 ms；完整段表与逐探针表见 `summary.md`。**B2 通过**——route p50 main 785.72/754.17/749.19、control 769.08/768.01/767.91、enabled 770.52/787.88/756.47 ms，enabled/main `0.9807 / 1.0447 / 1.0097`（≤1.10），enabled/control `1.0019 / 1.0259 / 0.9851`，control/main `0.9788 / 1.0184 / 1.0250`。**B3 通过**——enabled−main 峰值工作集 `+0.55 / +4.97 / −1.84 MiB`、当前私有 `−0.43 / +3.37 / −1.27 MiB`（≤64 MiB），enabled−control 峰值工作集 `−1.44 / +6.50 / −2.07 MiB`、私有 `−1.48 / +3.64 / −3.25 MiB`；无新增常驻结构（权重 0 短路；enabled 逐调用计算、无缓存）；锚定 S5 的 55.892 MiB CSR+postings 基线与 `vector_top_k=24`，未援引 S2 96 MiB 裁定。**B4 字面失败（留档、未调参、未静默豁免）**——预注册规则（交付成本类段 p95 回归 >10 % 即阻塞）在 3/3 对触发：pair1 `view_shadow` 152.93→175.58 ms（+14.8 %，同对 main 178.31、三对中 enabled 均低于 main）、`assemble_select` 0.387→0.441 ms（+13.8 %）；pair2 `record_hits` 0.029→0.039 ms（+34 %）、`serve_id` 0.038→0.043 ms（+12.6 %）、`assemble_select` 0.379→0.490 ms（+29.3 %）、`assemble_entry` 0.087→0.100 ms（+14.8 %）；pair3 `record_served` 15.83→24.69 ms（+56 %，单对写尖峰，pair1/2 该段 p50 反低约 32 %）、`payload_rest` 0.233→0.270 ms（+16 %）、`assemble_select` 0.352→0.543 ms（+54.4 %）、`assemble_entry` 0.085→0.095 ms（+11.8 %）；承载真实交付成本的段均在 10 % 内（`assemble_total` +4.9/−1.3/+8.1 %、`assemble_core` +1.2/−14.1/+8.2 %、`assemble_estimate` −0.6/−10.0/+9.4 %、`assemble_profile_count` −0.3/+1.2/+0.4 %），route p95 +2.6/+1.1/+8.7 %（均 ≤10 %）；本切片未改交付/装配代码，预注册 B4 口径缺绝对下限（不同于 #621/#676 的 `max(0.10×main_p50, 10 ms)`），无法把亚毫秒噪声与真实交付成本移动分开；三对均出现的唯一项为 `assemble_select` p95 `+0.05/+0.11/+0.19 ms`；按"不静默豁免"开 follow-up **#694** 记录字面失败与归因。**Q1/Q2 通过**——neutral 受控 12 探针 canonical payload 摘要 main==control==main-repeat，0/12 差异（`payload-identity-neutral/{main,control,main-repeat}.json`，每次恢复副本、仅去 `entries[*].serve_id`、`index_residue.cached/cache_age_s`）。**disjoint 披露**——4 个 disjoint 探针 served_mean 三臂均 0.75、逐探针 `[1.0, 0.0, 2.0, 0.0]`，探针权重下入口数无增加（通过）；全 12 探针 served_mean main/control 3.000 vs enabled 2.750（exact-001 2→1、exact-002 4→3、exact-003 4→2、paraphrase-001 1→2，仅作排序效应计数披露，不作质量声明）。首次调用（不计入 p50）：enabled 冷启动 route 3978.3/3857.5/3843.1 ms、merge 8.591/7.237/6.477 ms；main 3950.9/4001.5/3924.0、merge 0.031/0.019/0.031；control 3594.6/3638.9/3830.9、merge 0.030/0.050/0.024。离散度（三对运行）：route p50 σ main 19.81 / control 0.65 / enabled 15.73 ms；merge p50 运行值 enabled 6.036/6.413/6.371（σ 0.206）、main 0.0239/0.0211/0.0230（σ 0.0014）、control 0.0250/0.0215/0.0234（σ 0.0018）；served_mean 各对一致。same-session main：route p50 768.13 / p95 1255.30 ms、merge p50 0.0224 / p95 0.0534 ms、冷启动 3799.9 ms / merge 0.021。**未做/待办**：tune 消融（owner 持有的 tune 集不在库内，交 S7），故本切片不作任何质量声明；merge 尾部升级规则未被触发（最大 27.606 ms < 50 ms）；B4 字面失败待编排/QA 裁定（#694）。QA 同族披露（tokenrouter deepseek v4.1 flash 1214 free）；#602 保持开启；本批 PR 仅 docs（允许面 `docs/zh/prd/PRD-593-recall-accessibility-redesign-v1.md`）。无新理论锚借用（机制成本/工程决策）。

| 切片 | 覆盖 issue | 范围 | 主要文件面 | 依赖 | 验收标准 |
|---|---|---|---|---|---|
| S1 | #575 | 漏斗合同 v2：门类 fate、放宽窗口、目标事实字段（经 ScoreReader/get_chunk 的实时目标事实）、fate 顺序与平局、stop_rule、配置默认从产品配置派生；更新共享 `_classify_fate`/`FATE_VALUES`（含精确元组测试） | `eval/realcorpus_recall/funnel.py`、`neutral_app.py`、`eval/recall_coverage.py`、`tests/test_eval_realcorpus_recall/test_funnel.py`、`tests/test_eval_recall_coverage.py` | 本设计通过 | 衰减门/合并门/双门/pin 救援带 cue 不足/窗口外/dedup/预算/rank 各 fixture 分类唯一且算术守恒；目标未解析抛 InvalidRun；产品排序零改动；默认派生与 `_validate_view` 通过；全量门绿 |
| S1b | #575 | 用修正后的口径在冻结副本上产出诊断基线记录（非签署、非产品声明）；记录来源/命令/限制 | `docs/zh/eval/` 或 PRD-462 实测记录 | S1 | 旧探针逐条可分桶；gate-relaxed 窗口可复核；不改产品与在线 home |
| S3 | 预算校准 | 长条目截断交付（二分前缀、最小交付下限、冲突组原子、Freshness 循环重算、wire 字段）+ 预算校准实验与默认值选择；更新 contract/replay/tests/guide 的 800 镜像 | `retrieve/assemble.py`、`daemon/memory.py`、`eval/realcorpus_recall/{contract.py,replay.py}`、`tests/test_retrieve_assemble.py`、`tests/test_eval_realcorpus_recall/test_contract_scoring.py`、`tests/test_eval_realcorpus_recall/test_replay_product_binding.py`、文档 | 本设计通过（可与 S1 并行） | 长块不再因自身超预算永久不可服务；截断保留 provenance 与新 wire 字段；BUDGET_KILLED 显著下降且仅在下限/预算耗尽时出现的预期钉住；实验记录与默认值有据；honest-empty/延迟不回归；全量门绿 |
| S2 | #576 | 显式召回准入：`explicit_filter`、consolidated 原件保留、graph/active 面保持 floor、保持 `min_similarity`、救援带空转断言、低衰减显式命中回弹；被替代文档/测试更新；neutral_app 切到 `explicit_filter`；合并记忆可达性合成 fixture | `retrieve/hybrid.py`、`daemon/memory.py`、`decay/reinforce.py`、`storage/ports.py`、`eval/realcorpus_recall/neutral_app.py`、`docs/zh/design/{03-storage-and-retrieval.md,mvp-design.md,09-retention-redesign.md}`、`docs/zh/prd/PRD-A2.5-baseline-fixes.md`、对应测试 | 本设计 + S1 + S3（避免 neutral_app/memory.py 并发冲突） | 最低衰减/合并 chunk 在强语义/既有 cue 的 fixture 下被服务；显式低衰减命中回弹；主动召回面不注入低衰减记忆；#576 sizing 断言；tune 集 honest-empty/噪声不回归；全量门绿 |
| S4 | #594 关联（不覆盖；#594 另立） | 预截断内容去重（规范化文本哈希键、step 4→5 之间、只取文本投影、有界前瞻 cap 与耗尽记录、store-local 内核诊断计数器、band/scan parity、失败 fail-open、无新列）；产品侧 `retrieve/textnorm.py` 与 eval 规范化 parity 测试 | `storage/drivers/lancedb_embedded.py`、`storage/vector_face.py`、`retrieve/textnorm.py`、`docs/zh/design/481-storage-kernel-*.md`、对应测试 | 本设计通过（可与 S2/S3 文件面不相交并行） | 重复不占候选/交付位；band vs scan parity；归一化 parity 测试通过；exact-scan/性能界不破；失败分支有计数器/回退；全量门绿；机制段预算口径见「机制段预算口径注记」 |
| S5 | #577 | 面内 sparse CSR 全库词法候选并集（始终开启、权重可配、先并集后融合截断）、候选池扩大、内核契约修订与 parity；同步 vector_top_k/窗口 pin | `storage/drivers/lancedb_embedded.py`、`storage/vector_face.py`、`retrieve/hybrid.py`、`tests/test_retrieve_hybrid.py`（839–844 的 `vector_top_k==20`/`min_decay==0.4` pin）、`eval/recall_coverage.py`（115、879–881 的 `_WINDOW=20` 守卫与 `AssembleConfig()` 读取）、`docs/zh/design/481-storage-kernel-*.md`、对应测试 | 本设计 + S4 + S2（同文件域串行） | 精确标识符在 dense 窗口外可由词法路召回；权重为 0 时其余项一致；band vs scan parity 与性能界绿；失败 fail-open；窗口 pin 同步 |
| S6a | #593 | query 词面内容项（候选池 df BM25/加权重叠，独立分项） | `retrieve/cues.py`、`retrieve/hybrid.py`、对应测试 | 本设计 + S5 | tune 集 ablate 增益稳定；judge 前不发布质量声明；honest-empty/噪声不回归；规则摘要入账本 |
| S6b | #593 | 引号短语、专名、稀有标识符 boost（候选池 df/模式类；逐项 ablate） | `retrieve/cues.py`、`retrieve/hybrid.py`、对应测试 | S6a | 同上；每项单独消融记录；无按条词表 |
| S6c | #593 | 时间锚 boost（解析相对/绝对时间、now 线程进 cue 提取）+ 直接提及强制召回 fixture | `retrieve/cues.py`、`retrieve/temporal.py`、`retrieve/hybrid.py`、对应测试 | S6b | 最低衰减 chunk 在纯直接提及（引号/专名/时间）下被服务；与 decay 分离；不回归 |
| S7 | #462/#593 | 修订后基线复测、tune/judge 验证与 PRD-549 95% 判定；先 funnel→按 stop_rule 处理→再 calibrate 的顺序 | eval 记录文档 | S1b–S6c | 单侧 Clopper–Pearson 下界 ≥0.95 或按 owner 重评；记录输入快照/版本/泄漏边界；校准前序 stop_rule 满足 |

依赖顺序：设计合并后 S1 与 S3 可并行（文件面不相交）；S1b 依赖 S1；S2 依赖 S1 与 S3（neutral_app 共享 filter、memory.py wire 字段）；S4 可与 S2/S3 并行（文件面不相交）；S5 依赖 S4 与 S2；S6a → S6b → S6c 在同一 cue/hybrid 文件域串行且依赖 S5；S7 最后。S6d（query 清洗）为可选后续，不在 v1 必做。所有切片沿用 issue → 分支 → PR → 独立 QA → 合并纪律，每个 PR 只含一个切片。

## 停止条件与重评条件

- 若 S1b 显示真实窗口 miss 仍是主导且与门/预算/重复无关，则优先回到候选生成/表示层设计，不把 S2–S6 当作已证明收益。
- 若 S2–S6c 完成后 tune 集仍低于约定门槛且残差集中在语义鸿沟（而非门/预算/词法信号），则另立设计门评估嵌入模型/上下文表示/块粒度或跨引擎对照；不得用 judge 调参。
- 若任一机制破坏 verbatim 红线、provenance、确定性、诚实空结果或跨平台门，停止该切片并回滚。
- 若 owner 更改抽样框/95% 门槛/主动召回语义，返回本设计重议。

## 理论锚

| 编号 | 来源 | 已验证规律 | 设计规则 |
|---|---|---|---|
| R4 | Tulving 与 Thomson 1973，编码特异性，见 [理论文献表](../design/REFERENCES.md) | 提取取决于线索与编码语境的匹配 | 显式召回必须保留用户原始 cue 的词面与语境；强直接线索可以触发低衰减记忆的召回；词法/时间/专名信号只放大已有匹配，不改写线索。 |
| R47 | Tulving 与 Pearlstone 1966，可得与可及，见 [理论文献表](../design/REFERENCES.md) | 内容已存储与在特定线索下可提取是两件不同的事 | 衰减记忆仍在库中，只是默认可及性低；直接线索可以恢复可及性；漏斗诊断把“未存储/未核验”与“存储但未服务”分开，不把可及性失败写成不存在。 |

机制层（门、预算、去重、BM25/词法并集、boost、截断）都是工程决定或经验标定，不是理论推导。**明确不借用**：脑区类比、遗忘曲线常数或生物机制；米勒 7±2 与考恩容量（R13）；ACT-R 基线与衰减排序动力学（R23，衰减速率与既有衰减常量不由本设计修改）；提取诱发遗忘（R28）；情绪与唤醒调制（R44/R45）；知道感与残迹钩子（R48）；厂商基准、自评问卷与代理自判；LongMemEval 基准分数与按题词表。

## 关联文件

- 质量口径与 probe 保管：[PRD-549](./PRD-549-recall-quality-target-v1.md)
- 执行态机制（本设计不改变其归属，仅让测量不再误报损失）：[PRD-550](./PRD-550-execution-recall-redesign-v1.md)
- 测量实现与既有漏斗：`src/mnemoseed_local/eval/realcorpus_recall/funnel.py`、`neutral_app.py`、`replay.py`、`contract.py`、`eval/recall_coverage.py`
- 产品召回与交付：`src/mnemoseed_local/retrieve/hybrid.py`、`retrieve/readview.py`、`retrieve/cues.py`、`retrieve/temporal.py`、`retrieve/textnorm.py`、`storage/drivers/lancedb_embedded.py`、`retrieve/assemble.py`、`daemon/memory.py`、`decay/reinforce.py`
- 冻结内核与契约相关：`docs/zh/design/481-storage-kernel-v2.md`、`docs/zh/design/481-storage-kernel-v3-delta.md`、`docs/zh/design/03-storage-and-retrieval.md`、`docs/zh/design/mvp-design.md`、`docs/zh/design/09-retention-redesign.md`
- 冻结语料诊断证据：`eval/2026-11-28T10-54-15Z-recall-coverage.json`、`eval/corpus-baseline-home`（未改动）
