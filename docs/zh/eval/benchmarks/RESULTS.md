# 外部记忆基准结果账本（PRD-604）

本文件是 [PRD-604](../../prd/PRD-604-external-memory-benchmarks-v1.md) 的结果账本（`RESULTS.md`）。它只记录聚合指标、问题 id、参数与代码/数据版本，**不记录数据集正文、检索文本或查询文本**（G9 custody 范围）；它也不是 `runledger.py` 账本，不构成质量声明。v1 只用于内部记录与 PR 引用，不做外部公开对比声明（PRD 协调者决定 2026-12-26）。

纪律：

- Smoke/dev 运行是 **reporting-only**，没有 pass/fail 门槛，不是第二道调参/放行门；`n<10` 的 cell 不作结论。
- `--limit N` 与 `status: partial` 的结果 `non_claimable=true`，不得用于声明。
- held-out 不参与调参；held-out“只跑一次”是纪律而非技术强制，每次运行都必须在本账本留痕并说明是否 held-out。
- 逐题结果写入 `eval/benchmarks/results/`（gitignored），不入库；本文件只写聚合摘要与 id。
- 外部 benchmark ≠ PRD-549 judge 流程；`HybridConfig` / S6 权重仍只能在 PRD-549 tune 分集调。

## 固定参考数字（顶部参考表）

参考来源（访问日期均为 2026-12-26）：

- MemPalace 本机 fork `G:\Development\mzm-mempalace`，HEAD `81c20ee77b40a8b4d27418e5015c521255c4d2ff`（MIT）：`benchmarks/locomo_bench.py`、`benchmarks/BENCHMARKS.md`、`benchmarks/results_locomo_raw_session_top10_20260414_1634.json`、`benchmarks/results_mempal_raw_session_20260414_1629.jsonl`、`benchmarks/lme_split_50_450.json`。
- Mem0 `memory-benchmarks` GitHub `mem0ai/memory-benchmarks`，commit `4b61c5d31b9c668a12b4f5e78064248a02c82d2b`（Apache-2.0）：`README.md`（managed platform v3 数字）。
- 仓库研究文档：`docs/zh/design/research-agent-memory-benchmarks.md`。

### 表 A — 检索召回参考行（Mode R）

| 数据集 | 参考行 | 粒度 | 指标 | 参考数字 | n | 来源（repo@commit / 文件 / 日期） | 可比性注记 |
|---|---|---|---|---|---|---|---|
| LoCoMo | MemPalace raw（Chroma 默认 all-MiniLM-L6-v2，无 LLM） | session | evidence fraction @ top-10 | **0.6029** | 1,986 | `mzm-mempalace@81c20ee:benchmarks/results_locomo_raw_session_top10_20260414_1634.json`（运行 2026-04-14；2026-12-26 复算均值 0.602874486） | 我们复算确认公式与分母：唯一 evidence session id 在 top-10 中的比例；空 evidence 记 1.0；4 题空 evidence。分类型参考：cat1 0.5902 (282)、cat2 0.6921 (321)、cat3 0.4604 (96)、cat4 0.5809 (841)、cat5 0.6188 (446)。 |
| LoCoMo | MemPalace raw | dialog | evidence fraction @ top-10 | 无 headline 结果文件 | — | `mzm-mempalace@81c20ee:benchmarks/locomo_bench.py` | dialog 粒度只有公式（`evidence_to_dialog_ids=set(evidence)`，复合 evidence 字符串 `D8:6; D9:17` 视为单个原子 id），无公开 headline 数字；仅作协议行。 |
| LoCoMo | MemPalace hybrid_v5 | session | evidence fraction @ top-10 | 0.889 | 1,986 | `mzm-mempalace@81c20ee:benchmarks/BENCHMARKS.md`、`results_locomo_hybrid_session_top10_*.json` | 不同臂（关键字 + 姓名启发式 rerank）；不与 raw 行混排。 |
| LongMemEval | MemPalace raw | session | recall-any@5 / recall-any@10 / NDCG@10 | **0.966 / 0.982 / 0.889** | 500 | `mzm-mempalace@81c20ee:benchmarks/results_mempal_raw_session_20260414_1629.jsonl` | 指标是“任一 answer session 命中”（二值）与二值增益 NDCG，**不是** LoCoMo 的部分计分 evidence fraction。 |
| LongMemEval | MemPalace raw 复刻（R0 核对） | session | recall-any@5 | 约 0.960（48/50，±1 题） | dev 50 | PRD-604 第 32 行；`benchmarks/lme_split_50_450.json` | dev 50 只是协议解读核对；1 题 ≈ 2pp（σ≈2.8pp），96.6% 是 500 题 headline，两者不得混写。 |
| LongMemEval | MemPalace hybrid_v4 | session | recall-any@5 | 0.9844 | 450 | `mzm-mempalace@81c20ee:benchmarks/BENCHMARKS.md:489-495` | 该 450 含 3 道被 `hybrid_v4` 调过题的污染（`d6233ab6`、`4dfccbf8`、`ceb54acb`），**不是 clean held-out**；我们的 clean held-out = 450 − 3 = **447**（primary clean 数），450 行保留为 reference-comparable 行并加脚注。 |

LoCoMo 参数钉定（PRD-604 第 34–39 行）：

- headline 必须显式 `top_k=10`；MemPalace CLI 默认 top-k 是 50，不是 headline。
- **`non_headline` 按臂语义**（结果 `retrieval_params.non_headline_semantics` 与 `split_caveat` 同步记录）：R1 在 `top_k != 10` 时 `non_headline=true`；R2 仅在 `r2-matched-k` 且 `matched_k != 10`（即 `matched_k=50`）时 `non_headline=true`；`r2-default`（`top_k=8, budget=800`）是声明的 R2 headline 臂，其 `non_headline=false` 但 `reference_top_k_aligned=false`（`reference_top_k_aligned` 统一表示 `top_k == 10`，`r2-matched-k` 的 `matched_k=10` 为 true）。非 headline 参数行不与 headline 行合并。
- R2 命中映射只接受带 profile 命名空间前缀的 provenance（`<profile_id>/<session_id>`）；裸 session id 或外来前缀一律记 `noise::unmapped`，不回退文本哈希。
- 空 evidence 题记 1.0，并单独披露题数（`retrieval_params.empty_evidence`，含 qid 列表）。
- `evidence_fraction` 是证据 id 被找到的比例（部分计分），不是“命中任一即 1”；与 LongMemEval 的 recall-any 不同列。
- 复合 evidence 字符串 `D8:6; D9:17` 按参考实现语义：dialog 粒度视为单个原子 id（永不匹配任何 `dia_id`）；session 粒度按正则 `^D(\d+):` 只取第一个前缀（`session_8`）。这是参考实现行为，我们复刻并在结果中记录。

### 表 B — Mem0 QA 准确率（Mode Q 参考，单独分栏，不与表 A 合并或排名）

| 数据集 | Mem0 managed v3 top-200 | Mem0 managed v3 top-50 | 说明 |
|---|---|---|---|
| LongMemEval | 94.4% | 94.8% | `mem0ai/memory-benchmarks@4b61c5d` README（访问 2026-12-26）；自定义 `--per-type 5 --seed 42` 默认只跑 30 题，`--all-questions` 才 500。 |
| LoCoMo | 92.5% | 91.8% | 同来源；默认 `--categories 1,2,3,4` = 1,540 题（1,986 − 类别 5 的 446）；judge 为结构化 CORRECT/WRONG。 |

可比性注记：

- QA accuracy（含抽取器/嵌入/answerer/judge）不是检索召回；不得与表 A 的 retrieval recall 同列比较或直接排名。OSS 不同抽取模型的数字另表。
- Judge 效度 caveat：研究文档记录 LoCoMo judge 与人工一致率 43.67%，LoCoMo-Refined 86.33%；LongMemEval 主判词优先官方 evaluator prompt。
- 产品 `POST /memory/recall` 的 `top_k` 上限是 100，无法取 200：Mode Q 产品臂只报告 cutoffs 10/20/50 并记录偏离（Mode Q 属 B3，v1 默认不跑）。
- BEAM：v1 不做，仅记录 Mem0 来源数字与访问 commit。ConvoMem：v1 不做（本地 250 条均值 0.9287 采样/revision 未钉，不可复现），待固定 HF revision 后另立切片。

### 表 C — 我方配置与参考行的结构差异（每次记录随行注明）

- **嵌入不同**：我方 R1 使用产品 bge-m3（`bge_m3_onnx`，截断 1024，CLS pooling）；参考行是 Chroma 默认 all-MiniLM-L6-v2。R1 结果中 `reference_embedder` 记录参考身份，`embedding_identity` 记录我方身份。
- **R2 子臂分列**：`r2-default`（`top_k=8, budget=800`，产品默认，R2 headline 主列）与 `r2-matched-k`（`top_k=10` 对齐参考 headline；`top_k=50` 为非 headline 参数，`budget=100000` 非约束）永不合并成一列。`min_similarity=0.45` 底线保留，报告 `empty_response_rate`、`floor_dropped`、tokens、返回条数。逐臂 `non_headline` 语义：R1 为 `top_k != 10`；R2 仅 `r2-matched-k` 且 `matched_k != 10`；`r2-default` 是 R2 headline 臂（`non_headline=false`，`reference_top_k_aligned=false`）。
- **R2 已接受偏离（B2a 合入版）**：隔离 temp home 中 `decay.enabled=false`（关闭衰减）；命中映射的 session 来源是 chunk 时间戳 provenance（`chunk_provenance_session_id`），而非 PRD Mode R 段落的 MetaStore 措辞；ingest session id 带 per-profile 命名空间前缀（`<profile>/<session_id>`）。LoCoMo R2 隔离单元是**每段对话一个 profile**，`now` 无题目日期时使用声明的固定运行时钟并在 `now_basis` 记录（真实 LoCoMo 无 `question_date` → `fixed_run_clock`）。
- **R2 不变量**：每臂两次快照恢复得到相同 determinism digest；中性面（`create_app(neutral=True)`）执行 recall 且不改写 home；跨 profile 无泄漏；不接触 live home 与端口 7788；R2 v1 不走嵌入缓存。
- **LoCoMo 分裂**：LoCoMo 没有参考 dev/held-out split；打包的 `splits/locomo-smoke.json` 是项目自定义：`dev` = 第一段对话 `conv-26` 的全部 199 题，`held-out` = 其余 9 段对话 1,787 题（总计 1,986）。split 元数据由参考结果文件的 sample 顺序与每题数推导（未读数据集正文），数据集获取后必须重新核对。`clean-held-out` 仅适用于 LongMemEval，LoCoMo 分支显式拒绝。

### 表 B1 — Mode Q（QA 准确率）账本行格式（B3，单独分栏，不与表 A 合并）

Mode Q 默认不运行；只有在显式 provider/model/base_url/key 引用、显式价格与 `--max-budget`、显式 `--approver` 均配置后才运行；缺少任一项即拒绝（fail closed），不会隐式回退到环境变量或付费兜底。`--predict-only` 写预测工件与 digest，`--evaluate-only` 校验 digest（dataset/config/code/top_k/cutoffs/model/prompt）不一致即拒绝；`evaluate-only` 从已存检索重跑 answerer+judge，retrieval-judge 模式只重判、不调用 answerer，且不重新查询检索。

| 日期 | commit | 变更 | benchmark | mode | arm | judge_mode | split | n | cutoffs | 关键指标 | answerer_model | judge_model | prompt | approver | budget | judge_caveat | 结果路径 | held-out? | non_claimable | 备注 |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|

- `mode=qa` 行必须记录 `answerer_model`、`judge_model`、`prompt` 身份（name/version/source/sha256）、`approver` 与 `budget`（`max_budget_usd` 上限、preflight `estimated_cost_usd`、实际 `spent_cost_usd`，且 `spent_cost_usd <= max_budget_usd`）。
- 关键指标写 `accuracy@10` / `accuracy@20` / `accuracy@50` / `accuracy@200` 等 per-cutoff 聚合与 overall；cell 同时记录 `empty_response_rate`、`floor_dropped`、`returned_count_mean`、`tokens_used`。预测工件同时记录逐题 predicted answer / judge raw / reason（结果工件在 gitignored `eval/benchmarks/results/`，不入库）。
- Prompt 身份按题类型/abstention 记录：LongMemEval 官方 `get_anscheck_prompt` 按 `question_type`（default/temporal-reasoning/knowledge-update/single-session-preference）与 `_abs` abstention 分支各有独立模板与 `prompt_identity.sha256`；结果在 `judge_prompts` 映射中逐键记录，`judge_prompt`/`prompt_identity` 记录单键身份或 per-type composite 身份；每题 `judge_prompt_key` 标明所用模板。官方判词解析按上游语义（`'yes' in response.lower()`，空响应 fail-closed 列为记录偏离）。**上游模板漂移缺口**：LongMemEval 官方模板转录时对照的是上游 `main`，未钉定上游 commit SHA（`datasets.lock.json` 中 `longmemeval` 的 `revision` 为 null，本地无上游 checkout 或数据集缓存可核），不足以对上游漂移做可复现核对；待钉定上游 commit 后再补漂移检查。Mem0-comparable 行（`--arm qa-mem0-comparable`，`comparability=mem0-comparable`）使用 `mnemoseed` 自有 reimplementation prompt 并显式记录偏离（上游 `mem0ai/memory-benchmarks@4b61c5d` 的 `benchmarks/longmemeval/prompts.py` 是统一长 prompt `JUDGE_PROMPT`/`get_judge_prompt`，本模板未逐字复制，不声称上游 identity）；LoCoMo 为 `locomo-structured-judge`。每行记录 `prompt_version` 与 `judge_prompts` 的 `sha256`。
- 产品臂（`qa-product`，`POST /memory/recall` 的 `top_k` 上限 100）只报告 cutoffs 10/20/50，并对 200 记录显式偏离（`cutoff_deviations`：`cutoff=200, action=omitted, reason` 写明 100 上限与 `qa-protocol` 替代）；`top_k` 被夹到 100 时同时记录 `retrieval_params.top_k_deviation`；不得静默丢 cutoff。需要 cutoff 200 时另跑 `qa-protocol`（store-level 协议臂，`non_product=true`），并标明非产品面。
- 默认采样：LongMemEval `--per-type 5 --seed 42` = 30 题（`--all-questions` 才 500）；LoCoMo 默认 `--categories 1,2,3,4` = 1,540 题（`--with-evidence` 才把 evidence 放进 judge prompt），LoCoMo 结构化 judge 输出 CORRECT/WRONG。Mode Q 只评估全量抽样面（`split=full`）；`--split` 非 full 直接拒绝并说明原因，不静默忽略。
- 预算硬上限：preflight 与本调用最坏成本都使用 prompt token 上界（UTF-8 字节数 + 每消息固定开销 + prompt 固定开销；completion 以 `max_tokens` 为界）。preflight 对 judge 输入的估算把 answerer 生成的答案按每 completion token 最多 4 UTF-8 字节预留（`max_tokens * 4`）；该 4 字节/token 只是假设，若实际 completion 文本每 token 超过 4 字节，preflight 估算会偏低，因此 preflight 不是端到端严格 fail-closed 上界。逐调用预扣使用实际调用消息的 prompt UTF-8 字节上界与 `max_tokens` 最坏输出成本（`remaining >= worst_case`）；调用后把 provider 上报的实际 usage 计入累计 `spent_cost`，累计 `spent_cost` 超出 `max_budget` 即 fail-closed 且不写结果/预测工件；调用后守卫只比较累计实际成本与 `max_budget`，不校验单次上报 usage 是否超出预留最坏值。
- Predict/evaluate 分离与双 digest：`predictions_digest` 始终是已存预测工件（检索上下文、元数据、预测答案）的 digest；`evaluated_answers_digest` 覆盖本次结果实际记录的 predicted answer 与 judge raw/reason/verdict。`--evaluate-only`（answerer+judge）会从已存检索重新作答，因此该 digest 可与 `predictions_digest` 不同；retrieval-judge 只重判。evaluate-only 对 dataset/config/code/model/prompt/top_k/cutoffs/judge_mode/with_evidence/categories/采样参数任一不一致都以 `predictions digest mismatch` 拒绝。
- 凭据边界：`api_key_ref` 必须是 `env:NAME` 引用，结果只记录引用名与 `key_ref_kind=env`，不记录密钥值或环境内容；`base_url` 非 loopback 必须 https；无显式 provider/model/base_url/key/approver/max_budget/价格即拒绝。
- **所有 QA 行都必须披露 judge 身份与效度 caveat**（`judge_caveat` 字段）：LoCoMo judge 与人工一致率 43.67%，LoCoMo-Refined 86.33%；Mem0/LongMemEval 方法学局限（单一 LLM judge、抽取/嵌入/answerer/judge 捆绑在 QA accuracy 中、厂商自报数字未独立复现）；QA accuracy 不是检索召回，绝不与表 A 的 Mode R retrieval recall 合并或直接排名；Mem0 公开 QA 数字另表并保留可比性注记。
- 数据集/检索文本/查询文本与凭据不得写入本账本；结果中只记录 `key_ref` 引用（如 `env:NAME`），绝不记录密钥值或环境变量内容。是否外部发布另由 owner 决定（v1 不发布）。

## 账本条目格式

每条记录一行/一节，固定字段：

| 日期 | commit | 变更 | benchmark | mode | arm | granularity | split | n | 关键指标 | 结果路径 | held-out? | non_claimable | 备注 |

- 关键指标必须写指标名（`evidence_fraction@10` / `session_recall_any@5` 等）；R2 必须同时给 `empty_response_rate`、`floor_dropped`、tokens、返回条数；n<10 的 cell 标 `不作结论`。
- 结果路径指向 `eval/benchmarks/results/` 下的本地 JSONL（gitignored）或临时 smoke 输出；入库前不得包含数据集/查询正文。
- 数据集未获取/未钉定时：写 `pending acquisition`，不得写真实数据数字。

## 初始记录（2026-12-26，B2b 分支 `batch/607-bench-locomo`，base `4feca35`）

### E0 — 数据集可用性与 manifest 决定（2026-12-26）

- 检查结果：`src/mnemoseed_local/eval/benchmarks/datasets.lock.json` 中 `locomo`（与既有 `longmemeval` 一样）为 **unpinned**（`revision`/`bytes`/`sha256`/`license`/`access_date` 均为 null），`verify_dataset("locomo", …)` 以结构化 `DatasetRefused`（“not pinned; acquisition required”）拒绝；本地 bench 缓存（`MNEMOSEED_BENCH_CACHE` 未设置，`%TEMP%/mnemoseed-benchmarks` 不存在）与本地 MemPalace fork 均无 `locomo10.json` 数据本体；未联网下载、未伪造任何 hash/revision/bytes。
- 结论：**真实 LoCoMo/ LongMemEval dev baseline 均 `pending acquisition`**。获取后需补齐：`locomo10.json` 的 HF/GitHub revision、bytes、SHA-256、license、access_date 并置 `pinned=true`；重新核对 `splits/locomo-smoke.json` 的 qid 列表；提供显式 bge-m3 模型缓存目录（`--model-cache` / `MNEMOSEED_BENCH_MODEL_CACHE`）用于真实嵌入。此前所有真实数据运行 fail-closed，不产出数字。

### E1 — 合成 smoke fixture 基线（**non-claimable，合成数据，不可宣称**）

- 数据：`tests/test_eval_benchmarks/bench_support.py` 的合成 LoCoMo fixture（1 段对话，4 题；非真实数据；fake embedder；fake model cache）。入口：`tests/test_eval_benchmarks/locomo_smoke.py`（reporting-only）。
- 预注册预算（测量前写入 `locomo_smoke.PRE_REGISTERED_BUDGET`）：R1 session ≤ 30.0 s、R1 dialog ≤ 30.0 s、R2-default ≤ 60.0 s、R2-matched-k ≤ 60.0 s、四臂合计 ≤ 180.0 s、R2 ingest 成本行 ≤ 30.0 s、RSS ≤ 2048 MB。
- 实测（2026-12-26，本机 Windows，`uv run python tests/test_eval_benchmarks/locomo_smoke.py`）：

| 臂 | granularity | n | split | evidence fraction | empty_response_rate | floor_dropped | tokens | 平均返回 | wall (s) | RSS (MB) | R2 ingest 成本行 (ms) | determinism digest（截断） |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| r1 | session | 4 | dev（合成） | `evidence_fraction@10` = 0.875 | 0.0 | 0 | null | 3.0 | 0.069 | 124.5 | not_measured | `bbae838b6a79…` |
| r1 | dialog | 4 | dev（合成） | `evidence_fraction@10` = 0.625 | 0.0 | 0 | null | 5.0 | 0.080 | 124.6 | not_measured | `4d4a64254dd4…` |
| r2-default | session | 4 | dev（合成） | `evidence_fraction@8` = 0.75 | 0.0 | 4 | 108 | 3.0 | 2.309 | 167.4 | 644.1 | `39befc2ec907…` |
| r2-matched-k (10) | session | 4 | dev（合成） | `evidence_fraction@10` = 0.75 | 0.0 | 4 | 108 | 3.0 | 1.705 | 172.3 | 468.7 | `a99927a50753…` |

- 四臂合计 wall 4.163 s，全部预算检查 `within_budget=true`、`all_within_budget=true`。sample digest：R1 两臂 `1f604d2fb15e…`，R2 两臂 `41778bd91480…`。（2026-12-26 QA 跟进后复跑：R1 双跑校验在第二次通过 provider embedder 无缓存重算，determinism digest 与首轮一致。）
- 记录：结果路径为临时目录（已清理），不写真实数据工件；`claimable=false`、`non_claimable=false` 仅表示未加 `--limit`（合成 fixture 本身不可宣称，见首行）。
- 成本模型三行（每臂）：R1 臂 cold_cache_build 与 warm_r1 measured、R2 ingest not_measured；R2 臂前两行 skipped、R2 ingest measured（fake embedder，非真实 bge-m3 计时）。
- 这些数字仅验证协议/管线、确定性与预算结构，**不是** LoCoMo 结果；真实 dev baseline 见 E2。

### E2 — 真实 dev baseline：pending acquisition（待补）

- 预留字段（获取后填写，仅聚合与 id）：日期 / commit / 变更 / benchmark=locomo / mode=retrieval / arm=r1(session、dialog) + r2-default + r2-matched-k(10) / split=dev（conv-26，n=199）/ 关键指标（`evidence_fraction@10`、`evidence_fraction@8` 及 R2 empty_response_rate/floor_dropped/tokens/返回条数）/ 结果路径 / held-out?=否 / non_claimable=否 / 备注（embedder 版本、model tree hash、数据 revision 与 SHA-256、warm 运行预算实测）。
- held-out（其余 9 段对话，n=1,787）只跑一次并留痕；不得用于调参。

## 每次更新工作流（实现后生效）

- 召回/存储/词法/查询侧改动 PR 合并前跑 smoke（或引用最近同基线结果）：LongMemEval dev 50 Mode R（R1 + R2 两子臂）+ LoCoMo 固定子集 Mode R；PR 正文附 aggregates 与 base→head 对比；docs/chore PR 免跑。
- Full tier（LongMemEval 500 分 dev/clean-447/450，LoCoMo 全量 1,986）由协调者在里程碑触发并追加本账本。
- 任一结果与 held-out 泄漏/调参冲突：作废该声明，回到 dev 重做；协议更新（数据集/指标/模型变化）按新版本另起记录，不混写历史。
