# 外部记忆基准对照 v1（#604）

版本 v1。本文件是 #604 的设计门规格，只定义外部 benchmark 的协议映射、模式、数据集钉定、模式边界、切片与验收；不实施代码、不下载数据集、不发起任何 LLM 调用、不运行真实数据评测。

## 来源摘要

- Owner 请求（2026-12-26）：采用 Mem0、MemPalace 等使用的 benchmark 方式与标准，测试每次更新优化后的记忆表现，以便更直观地横向比较。
- 外部协议来源（2026-12-26 核对）：
  - MemPalace benchmarks（本机 fork `G:\Development\mzm-mempalace`，HEAD `81c20ee77b40a8b4d27418e5015c521255c4d2ff`，MIT）：`benchmarks/longmemeval_bench.py`、`locomo_bench.py`、`convomem_bench.py`、`BENCHMARKS.md`、`README.md`、`lme_split_50_450.json`、`results_*` 结果文件。
  - Mem0 `memory-benchmarks`（GitHub `mem0ai/memory-benchmarks`，commit `4b61c5d31b9c668a12b4f5e78064248a02c82d2b`，Apache-2.0，2026-12-26 访问）：`README.md`、`benchmarks/longmemeval/run.py`、`benchmarks/locomo/run.py`。
- 关联规格：[PRD-549 召回质量目标](./PRD-549-recall-quality-target-v1.md)（产品专属 judge 集）、[PRD-593 召回可达性/交付/词法检索重设计](./PRD-593-recall-accessibility-redesign-v1.md)（被跟踪的优化切片）、issue #462；仓库内既有 benchmark 研究：`docs/zh/design/research-agent-memory-benchmarks.md`。

## 目标与边界

目标是给 MnemoSeed Local 建立可复现的外部 benchmark 套件，使：

- 每次记忆优化（尤其 PRD-593 的 S1–S6 及后续召回/存储改动）能在同一数据集、同一配置下产出 before/after 数字；
- 我们的读数可与 MemPalace / Mem0 公开数字并列展示，但**按度量类别分栏并显式标注可比性差异**；
- 数据、模型、配置、代码版本、结果均可审计、可重跑、检索模式零 LLM 且确定性可验证。

不做：替代 PRD-549 的产品 judge 集；把 MemPalace 的 retrieval recall 与 Mem0 的 QA accuracy 混算或直接排名；把 benchmark 数据集放进仓库；隐式调用付费 LLM；在 held-out 上调参或宣称；改变产品排序/存储行为；重写为 MemPalace/Mem0；外部公开发布对比声明（另需 owner 决定）。

## 参考协议逐项钉定（R1 与参考数字）

### LongMemEval（MemPalace retrieval）

- 数据集：HF `xiaowu0162/longmemeval-cleaned` `longmemeval_s_cleaned.json`（500 题，6 类）。
- 语料单位与构造：每个 session 一个文档，内容为 `"\n".join(user turns)`；**没有 user turn 的 session 不入语料**（`longmemeval_bench.py:187-195`）。raw 参考行没有“assistant-reference 类问题改索引 full turns”的模式；hybrid_v2+ 是按题触发两段式、替换 top-5 docs 的 full-turn 逻辑（非独立记录项），默认 raw 行不采用；若选 hybrid_v4 行须一并实现该逻辑或把偏离写进结果行。
- 每题新建 collection（fresh 隔离），查询为 `question` 原文，候选深度 top-50（`n_results=min(50,len)`），报告 top-k = 5 与 10。
- 命中：`recall_any@k` = 任一 `answer_session_ids` 出现在 top-k；NDCG = 二值增益 NDCG@k；`_abs` 题没有特殊 abstention 评分，按普通 retrieval 处理（`answer_session_ids` 非空）。
- 参考产物：raw R@5 0.966 / R@10 0.982 / NDCG@10 0.889（`results_mempal_raw_session_20260414_1629.jsonl`，500 行，已复算）；hybrid_v4 held-out 450 R@5 0.9844（该 450 含下文 3 道被调过题的污染，不称 clean）。
- 参考模式：raw（Chroma 默认 all-MiniLM-L6-v2、无 LLM）与 hybrid_v4（见 `BENCHMARKS.md`）。R1 不要求复刻全部 hybrid_v4 启发式，但必须逐项记录选用的参考行；可加可选 R0 复刻臂（MemPalace raw 算法 + Chroma 默认 MiniLM，仅 dev 50 题跑一次）验证协议解读；dev 50 上 raw 复刻预期 R@5 约 0.960（48/50，±1 题），96.6% 是 500 题 headline，两者不得混写；R0 行不与产品数字混排。

### LoCoMo（MemPalace retrieval）

- 数据集：`snap-research/locomo` `data/locomo10.json`（10 段对话，1,986 QA pairs；类别 1–5）。
- 粒度与命中：session 或 dialog 粒度；检索召回 = **evidence id 被找到的比例**（部分计分），空 evidence 记 1.0（`locomo_bench.py:990-995`），不是“命中任一即 1”。报告必须写明粒度。
- top-k：公开 headline session top-10 0.6029（1,986 题复算）；CLI 默认 top-k 是 50，不是 headline 的 10 → 运行配置必须显式钉 `top_k=10`（另一行如跑 50 必须标为非 headline 参数）。
- 空 evidence 题单独披露数量（4 题按参考记 1.0）。

### ConvoMem（不纳入 v1 对比目标）

- 本地 MemPalace 结果 `results_convomem_raw_top10_20260414_1649.json` 是 **5 个类别 × 50 = 250 条**（无 `changing_evidence`），均值 0.9287，不是“6 类平均”；其采样为 HF API 目录顺序的前 N 条、revision 未钉、evidence 按文本包含判定、空集记 1.0 → 92.9% 不可复现，不得作为对比目标。ConvoMem 仅在后续用固定 HF revision 与固定采样 manifest 后另立切片。

### Mem0 QA accuracy（Mode Q 参考，可选）

- LongMemEval：默认采样 `--per-type 5 --seed 42` = **30 题**（非 500；`--all-questions` 才跑 500）；每题独立 user_id；ingest 2 条消息一对；`top-k=200`，cutoffs 10/20/50/200；answerer+judge 与 retrieval judge 两种模式；每个 cutoff 都做 answerer+judge（`evaluate-only` 会从已存检索重跑 answerer+judge，retrieval 模式只重判）。
- LoCoMo：隔离单元为**每段对话**（非每题）；默认 `--categories 1,2,3,4` → 恰好 **1,540 题**（1,986 − 类别 5 的 446）；`CHUNK_SIZE=1`，内容 `Speaker: text`，`speaker_a→user`，timestamp=session epoch；evidence 仅 `--with-evidence` 才进 judge；judge 为结构化 CORRECT/WRONG；LongMemEval judge 来自 `benchmarks/longmemeval/prompts.py` 的 `judge_yes_no`，非官方 GPT-4o evaluator。
- 公开数字（Mem0 managed platform v3，commit `4b61c5d` README）：LongMemEval 94.4% top-200 / 94.8% top-50；LoCoMo 92.5% top-200 / 91.8% top-50；OSS 不同抽取模型的数字另表。这些是 QA 准确率（含抽取器/嵌入/answerer/judge），不与 MemPalace retrieval recall 同列比较。
- 产品 `POST /memory/recall` 的 `top_k` 上限是 100，无法取 200：Mode Q 的产品臂只报告 cutoffs 10/20/50 并记录偏离；若需 200，另设 store-level 协议臂并标明非产品面，不得静默丢 cutoff。
- Judge 效度：仓库 `docs/zh/design/research-agent-memory-benchmarks.md` 记录 LoCoMo judge 与人工一致率 43.67%、LoCoMo-Refined 86.33%，以及 Mem0 等 benchmark 的方法学局限（约 53、107、147、174–180 行）；LongMemEval 主判词优先用官方 evaluator prompt，Mem0-equivalent prompt 仅用于 Mem0 可比行；所有 QA 行必须披露 judge 身份与效度 caveat。

### BEAM（不做）

BEAM（Mem0 README 的 1M/10M 切片：700/200 题，10 种能力；仓库研究文档对 BEAM 的口径为 100 段对话/约 2,000 题/4 档，二者来源不同）规模与成本过高，v1 不做；仅记录 Mem0 来源数字与访问 commit。

## 模式与臂

### Mode R — 检索召回（离线、零 LLM、默认模式）

- **R1 协议臂（protocol arm）**：严格按上面“逐项钉定”的某一参考行实现（默认 LongMemEval raw-session 行与 LoCoMo session/dialog 行，显式记录 top-k）；文档构造、候选深度、命中与 NDCG 公式与参考实现相同；嵌入/检索用我们的栈（bge-m3、PRD-593 后融合），并在结果中标明与参考的嵌入差异。可选 R0 复刻臂（MemPalace raw 算法 + Chroma 默认 MiniLM）只在 dev 50 上验证协议解读，不与产品行混排。
- **R2 产品臂（product arm）**：用 MnemoSeed 正常写入/召回路径测产品每次更新后的表现。
  - 隔离单元：每次 benchmark 运行一个隔离 temp home；LongMemEval 每题一个 profile，LoCoMo 每段对话一个 profile；必须有跨 profile 检索泄漏测试（产品 profile 过滤生效）证明不会串题；绝不接触 live home / 端口 7788 / 仓库冻结副本；复用 `isolation.py` 的校验与端口/配置钉定助手（只导入不修改）。
  - ingest：产品 `/ingest`（user/assistant events，`ts` = session 日期 epoch）+ `/session/end`；关闭 dream 自动触发与 auto-recall（记录配置）；记录 ingest 适配器版本与 chunk 数。
  - 召回请求：`{profile_id, query}` 且 `session_id=None`，不传 host/project/time_bucket；**两个命名子臂**：R2-default（`top_k=8, budget=800` 产品当前默认）与 R2-matched-k（`top_k=10` 或 `50` 对齐参考，budget 设非约束值并记录）；两子臂永不合并成一列。`min_similarity=0.45` 底线保留；报告 `empty_response_rate`、floor_dropped、tokens、返回条数。
  - 命中映射：只认 `kind=="chunk"`（PRD-549 规则）；graph 条目算 miss/noise；映射 source 为 MetaStore `provenance.session_id`（ingest 后只读），LoCoMo dialog 级允许规范化文本哈希回退；`answer_session_ids`/evidence id 映射规则在结果中记录。
  - 时间语义：ingest 的 `ts` 用 session 日期 epoch；recall 的 `now` 优先用该题 `question_date`，经 bench 工厂向 `MemoryService(clock=…)` 注入冻结时钟（或等价进程时钟冻结）；无法注入时不得静默运行，必须选择声明的固定运行时钟并记录 `now_basis`；产品若不保留 observation time，需披露 R2 的 temporal-reasoning 结构性弱项。
  - 确定性：定义 **determinism digest** 覆盖逐题 `(qid, served ids, ranks, metric values)`，排除 `timestamp`/`run_id`/`latency`/`rss`；R2 在 ingest 后恢复快照再跑 recall（复用 `neutral_app.restore_work_home` / `writable_state_digest` 模式），两次恢复得到相同 digest；R1 同样双跑校验 digest。每个子臂与每次双跑从同一 ingest 快照各自恢复；R2 召回跑在 `create_app(neutral=True)` 的 neutral 面上（检索不写状态）；任何非 neutral 语义须单列声明并按臂独立恢复。

### Mode Q — 端到端 QA 准确率（可选，显式 LLM 路由）

- 复刻 Mem0 Ingest → Search → Evaluate：隔离单元、默认采样、2 条消息一对/1 条一条、`Speaker: text`、top-k 与 cutoffs、answerer/retrieval judge、per-cutoff answer+judge、`predict-only` 与 `evaluate-only` 均按上面“Mem0 QA accuracy”逐项钉定；`evaluate-only` 必须拒绝 digest（dataset/config/code/top_k/cutoffs）不一致的预测工件。
- 模型与成本：answerer/judge 必须显式配置 provider/model/base_url/key 引用并记录身份、prompt 版本、温度/随机参数、dataset/model commit；未配置时拒绝运行；运行前打印成本估算与 `--max-budget` 上限，默认样本为 Mem0 的 30 题分层样本，不隐式使用付费兜底；运行账本行必须记录批准人、预算上限与模型身份；是否外部发布另由 owner 决定。
- 判词：LongMemEval 主判词用官方 evaluator prompt，Mem0-equivalent 仅用于 Mem0 可比行；LoCoMo 结构化 judge 并披露 research 文档 caveat；保留每题 predicted answer / judge raw / reason。
- 该模式属于度量工具，不在产品 recall 热路径上，不违反“热路径零模型调用”。

## 数据、隔离、缓存与成本

- **Manifest**：`src/mnemoseed_local/eval/benchmarks/datasets.lock.json`（schema 固定）每数据集记录 URL、HF revision、bytes、SHA-256、license/使用说明、access_date、split_sha256；split 文件例如 `src/mnemoseed_local/eval/benchmarks/splits/longmemeval-50-450.json` 从 MemPalace `lme_split_50_450.json` 复制并记录来源与哈希。`--dataset-path` 仍必须通过 manifest SHA-256 校验，无未钉定旁路。数据集本体不入仓库，放 `MNEMOSEED_BENCH_CACHE`（或 `%TEMP%/mnemoseed-benchmarks`）。
- **Split caveat**：LongMemEval 沿用 MemPalace 50 dev / 450 held-out 以保持 reference 可比；但该 450 含 `d6233ab6`、`4dfccbf8`、`ceb54acb` 三道 `hybrid_v4` 调过的题（`BENCHMARKS.md:489-495`），故 98.4% reference 并非 clean held-out。我们同时定义 clean held-out = 450 − 这 3 题 = **447** 作为 primary clean 数；450 行保留为 reference-comparable 并加脚注。每个 cell 必须写 n；n<10 不得作 delta 声明。dev 50 的各题型 cell 很小（如 single-session-assistant n=2），不得按题型做强结论。
- **隔离与模型**：隔离 home 的模型文件从本地缓存 **复制/播种** 进 temp home 并记录 model-tree content hash（`bge_m3_onnx@…` 模式）；模型缓存缺失时 fail-closed 报错，**不联网自动下载**模型；不写共享模型缓存到 live home。嵌入缓存不得包含业务状态。
- **缓存**：R1 用 eval-only 缓存包装（不改产品注册表），键含 `embedder_model_version`（模型树哈希）、driver/pooling/dtype、tokenizer identity、truncation 标志、normalized text hash、max_length（bge-m3 默认 1024；task prefix 对 bge-m3 无作用，记录而不参与语义）；有 cached-vs-direct 等价测试。**R2 in v1 不走缓存加速**（真实产品路径）；成本模型测出 R2 不可接受时另立设计门评估 benchmark-only driver，不在本切片私加产品驱动。
- **成本模型与续跑**：B1/B2 必须输出三行实测成本（cold cache build、warm R1、R2 ingest（seeded model，uncached embeddings）），smoke 预算只对 warm 运行预注册（且 base+head 两次）；支持 `--resume` 按 qid 追加 JSONL 与 `status: complete|partial`；`--limit N` 必须记录 n、sample digest 与非声明标记（write non-claimable flag）。

## 结果 schema、账本与每次更新工作流

- **结果 schema** `mnemoseed.bench-result/1`：`schema`、`run_id`、`timestamp`、`benchmark`、`dataset`、`dataset_revision`、`dataset_sha256`、`license`、`split`、`split_sha256`、`mode`（retrieval/qa）、`arm`（r1/r2-default/r2-matched-k/qa-product/…）、`code_revision`、`harness_version`、`status`、`config_digest`、`embedder_model_version`（tree hash）、`fusion_weights_digest`、`retrieval_params`（top_k/budget/floor/候选池等）、`now_basis`、`answerer_model`/`judge_model`/`prompt_version`、`cache_stats`、`latency_ms`、`rss_mb`；聚合指标含 per-cell `n`、`empty_response_rate`、`floor_dropped`、overall/per-type/per-category；逐题结果（qid、命中 ids、rank、metric、耗时、judge 结果与理由，不含凭据/敏感环境信息）存 `eval/benchmarks/results/`（gitignored，不入库）。
- **schema v1 原地扩展**：`mnemoseed.bench-result/1` 不升版本（`harness_version` 仍为 `"1"`，参与 `config_digest`），v1 内原地新增逐题/聚合 `fallback_matches`，以及 R2 `retrieval_params.ingest` 的 `per_unit` 与 `resumed_qids`；`determinism_digest` 投影加入 `fallback_matches`，本次改动前生成的结果文件重新校验会失败，必须重新生成。
- **账本**：`docs/zh/eval/benchmarks/RESULTS.md` 追加摘要（日期、commit、变更、benchmark/mode/arm/split/n、关键指标、结果路径）；只存聚合与 id，不写数据集/检索文本进 `docs/zh/prd/*.md`（G9 custody 扫描范围）；RESULTS.md 不是 `runledger.py` 账本，不构成质量声明。顶部固定“参考数字”表，列 MemPalace/Mem0 原始数字、来源（repo@commit/file）、日期与可比性注记。
- **Tier**：Smoke/dev = LongMemEval dev 50 Mode R（R1 + R2 两子臂）+ LoCoMo 预注册固定子集 Mode R；warm 运行需在预注册 wall-clock 预算内（B2 实测后写入），用于每次召回相关优化 PR 的 before/after 记录（**reporting-only**，不作 pass/fail 门，除非 owner 预先注册门槛）；Full = LongMemEval 500（dev/clean-447/450 分开）、LoCoMo 全量（+可选 ConvoMem 固定 revision）；Mode Q 在显式模型配置与预算批准下独立运行。held-out“只跑一次”是纪律而非技术强制：每次运行必须在 RESULTS.md 留痕并说明是否 held-out。
- **与 PRD-549 的关系注记**：外部 benchmark ≠ PRD-549 judge 流程；`HybridConfig` / S6 权重仍只能在 PRD-549 tune 分集调，外部 dev 仅作 reporting/方向参考，绝不用于宣称；held-out 不参与调参；dev 50 的抽样噪声（1 题 ≈ 2pp，σ≈2.8pp）必须在账本注明；smoke 是报告不是第二道调参/放行门。
- **每次更新流程（实现后写入 closeout/PR 规范）**：召回/存储/词法/查询侧改动 PR 合并前跑 smoke（或使用最近同基线结果），PR 正文/结果链接附 aggregates 与 base→head 对比；docs/chore PR 免跑；full 由协调者在里程碑触发并追加账本。

## 协调者决定（依 owner 2026-12-26 授权代裁：owner 原话“后续你都可以安排工作自动推进合并，你可以自行决定的不用停下来等我”；owner 可随时覆盖）

- 外部发布：v1 仅内部账本与 PR 记录，不做外部公开对比声明。
- Smoke 权限：reporting-only，无 pass/fail 门槛；n<10 的 cell 不作结论。
- Mode Q：默认不跑；显式 provider/model/预算批准后才跑；默认 LongMemEval 30 题分层样本、cutoffs 10/20/50（产品 top_k 上限 100，200 记录为偏离）。
- Split：保留 50/450 参考可比行 + clean held-out 447 为主 clean 数。
- ConvoMem/BEAM：v1 不做；ConvoMem 需固定 revision 后另立切片。
- R2 headline：R2-default 为主（产品默认 8/800），R2-matched-k 为辅（10/50），两列分列。
- 缓存/注册表：R1 eval-only 缓存；R2 v1 不走缓存、不加产品驱动。

## CLI 与接口草案（名称在实现切片冻结）

- `python -m mnemoseed_local.eval.benchmarks run --benchmark longmemeval --mode retrieval --arm r1|r2-default|r2-matched-k --split dev|clean-held-out|held-out|full --limit N --out ...`（locomo 类似）。
- `--mode qa --provider ... --answerer-model ... --judge-model ... --top-k 200 --top-k-cutoffs 10,20,50,200 --max-budget ... --predict-only|--evaluate-only`（产品臂 top_k 上限 100 并记录）。
- `verify-dataset --manifest ...`、`summarize --results ...`、`--resume`；测试用注入的假数据集/假嵌入/假 LLM，不联网。

## 切片与验收

| 切片 | 范围 | 主要文件面 | 验收标准 |
|---|---|---|---|
| **B1** | 基准核心：manifest/split 校验、隔离 temp home 生命周期与 fail-closed 模型播种、R1 eval-only 嵌入缓存、指标库（`session_recall_any@k`/`binary_ndcg@k`，不导入旧 `eval/recall_metrics.py` 的 Recall@k）、schema v1、LongMemEval Mode R R1 协议臂、CLI 骨架 | `src/mnemoseed_local/eval/benchmarks/`、`tests/test_eval_benchmarks/` | 假数据集端到端绿；SHA-256 不符拒绝；`--dataset-path` 仍校验；隔离/端口/不碰 live home 测试；R1 公式对照参考实现与合成 oracle；确定性 digest 双跑一致；无 LLM 调用；成本模型三行产出；全量门绿 |
| **B2a** | LongMemEval R2 产品臂：隔离 home + per-question profile、ingest 适配器（ts=session epoch）、R2-default/R2-matched-k、chunk→session 映射、now_basis、快照恢复 + determinism digest、跨 profile 泄漏测试、cost model | `src/mnemoseed_local/eval/benchmarks/`、`tests/test_eval_benchmarks/`（只导入 `isolation.py`/`neutral_app.py`/`replay.py`，不改它们；与 S1/S2 并发时不做跨面编辑） | 零 live-home 接触；跨 profile 无泄漏；两次快照恢复 digest 相同；`empty_response_rate`/floor/tokens 报告；`--resume` 与 partial 状态；warm smoke 预算预注册并测量；全量门绿 |
| **B2b** | LoCoMo Mode R（session/dialog，R1/R2 两臂）+ 账本 `RESULTS.md` + smoke 入口 + 初始 dev baseline 记录（仅聚合，勿入数据集文本） | 同上 + `docs/zh/eval/benchmarks/RESULTS.md`、smoke 脚本 | LoCoMo 公式/粒度/top_k=10 钉住；split/caveat/n 字段齐；baseline 可复现；smoke 在预注册预算内；无 live 接触；全量门绿 |
| **B3** | Mode Q：LongMemEval/LoCoMo 的 answerer+retrieval judge、cutoffs、predict/evaluate 分离与 digest 校验、显式 provider/预算/凭据边界、prompt 来源与版本；ConvoMem deferred past v1 | eval/benchmarks QA 模块、测试、文档 | 无显式配置拒绝运行；假 LLM 测 answerer/judge/predict/evaluate/digest 拒绝；成本估算与 max-budget 生效；不产生隐式费用；全量门绿 |
| **B4** | Full tier 首次运行与内部参考对照表（可比性注记、数据/代码/模型版本）；把 smoke 记录纳入召回 PR closeout 文档；里程碑复跑流程 | 账本、文档、运行工件（不入库大数据） | 账本含我们的 before/after、参数、参考数字分栏；可复现；clean-447 vs 450 分开；不夸大跨口径比较；不自动外部发布 |

依赖顺序：B1 → B2a；B1 → B2b（LoCoMo 部分可与 B2a 并行，账本/smoke 依赖 B2a 的成本模型）；B3 独立于 B2b 可后置；B4 最后。文件面与 PRD-593 切片的 `eval/realcorpus_recall/`、`retrieve/` 不相交；只导入现有隔离/快照助手，不修改它们（注意 S1/S2 正在改 `neutral_app.py`，B2a 需要复用其函数时以当前合入版本为准，不与其并发编辑）。每个切片走 issue → 分支 → PR → 独立 QA → 合并纪律。

## 理论锚

本设计是测量/工程基础设施，不引入新的记忆机制或认知理论。评估口径沿用 [REFERENCES](../design/REFERENCES.md) 的 R47（Tulving & Pearlstone 1966，可得与可及），仅用于支持“检索成功”与“下游回答正确”分开报告；不把 R47 当作记忆机制设计依据。**明确不借用**：厂商 benchmark 排名作为理论依据、脑区类比、遗忘曲线常数、LLM 自评/单一 judge 数字当作真实记忆能力、跨数据集/跨度量口径的直接合并排名、把 held-out 结果当调参信号。

## 停止条件与重评条件

- 数据集无法获取/许可不明/校验失败：停止对应 benchmark 并记录，不换源、不造假数据、不签假 pin。
- 运行时间或费用超过预注册预算：缩小到声明的 dev/smoke 子集（仍写清子集与口径），或推迟到里程碑；不得静默少跑题；`--limit` 结果标 non-claimable。
- 任一结果与 held-out 泄漏/调参冲突：作废该声明，回到 dev 重做。
- 若 Mem0/MemPalace 协议本身更新（数据集/指标/模型变化）：记录访问日期与 commit/版本，按新版本另起运行记录，不混写历史。
- 若 R2 成本模型证明 warm smoke 超出预注册预算：评估减小 dev 子集或另立设计门评估 benchmark-only 缓存驱动，不在本设计内擅改产品。

## 关联文件

- MemPalace 参考实现与结果：`G:\Development\mzm-mempalace\benchmarks\`（`longmemeval_bench.py`、`locomo_bench.py`、`convomem_bench.py`、`BENCHMARKS.md`、`README.md`、`lme_split_50_450.json`、`results_*`；HEAD `81c20ee`）
- Mem0 参考实现：`https://github.com/mem0ai/memory-benchmarks` @ `4b61c5d31b9c668a12b4f5e78064248a02c82d2b`（`README.md`、`benchmarks/longmemeval/run.py`、`benchmarks/locomo/run.py`，访问 2026-12-26）
- 仓库内 benchmark 研究：`docs/zh/design/research-agent-memory-benchmarks.md`
- 本地评估基础设施：`src/mnemoseed_local/eval/realcorpus_recall/isolation.py`、`neutral.py`、`neutral_app.py`、`replay.py`、`funnel.py`（只导入复用）
- 产品指标与设计：[PRD-549](./PRD-549-recall-quality-target-v1.md)、[PRD-593](./PRD-593-recall-accessibility-redesign-v1.md)、[REFERENCES](../design/REFERENCES.md)
