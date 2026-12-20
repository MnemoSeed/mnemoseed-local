# 真实语料召回诊断（A1）

入口点为 `uv run python -m mnemoseed_local.eval.realcorpus_recall`。默认源为个人 home，须显式指定输入以避开默认源。仅用于 #539 诊断，产品 CLI 不提供该入口，不进入 pytest 慢门禁，使用排除 7788 与 4096 的备用端口，与 synthetic rig 物理分离，不导入 synthetic embedder 或 stub dream。

## 1. 授权与报告边界

- 所有报告始终为 `authority=diagnostic`，PASS 既不支持 D3 放行，也不支持召回提升结论。
- 默认查询模式 `signed-v1` 校验 owner 冻结的整集摘要 `a43e94cb3460aa41fc0084297b8e683d08b4a3895176c410d001e67597028172` 与逐条摘要。
- 摘要为 UTF-8、按键排序的紧凑 JSON，且每个对象只移除自身的 `frozen_sha256`。这是完整性核对，不产生新签署。
- `--ad-hoc` 接受未署名草稿或列表，仅用于诊断。新的查询快照仍需 owner 署名。

## 2. 四字段与身份

`corpus_manifest.sha256` 是纯 JSON，钉住四个字段。

| 字段 | 内容 | 漂移 |
|---|---|---|
| `corpus_manifest_sha256` | 语料副本全树哈希，含逐文件路径、大小与正文哈希 | `INVALID_RUN`，报告 `UNKNOWN` |
| `config_sha256` | `config.toml` 快照 | `INVALID_RUN`，报告 `UNKNOWN` |
| `embedder_model_version` | 真 embedder。模型驱动按 `main>layer>preset` 优先级解析，取模型树内容哈希前 16 位十六进制 | `INVALID_RUN`，报告 `UNKNOWN` |
| `code_revision` | 制取副本时的来源字符串，仅作记录 | 不参与核验 |

实际只核验三项观察值，即语料副本全树哈希、`config.toml` 快照哈希与模型版本。`code_revision` 只记录来源字符串，从不独立验证。报告另记 `tested_code_revision`，取实际检出 HEAD，无法取得时为 `unknown`。`copy` 必须显式给出新的 `--pin`，且不得覆盖历史钉文件。

## 3. 输入与测量中立

- 仅接受离线静态输入，live 目录、live daemon 与现有 golden 数据不是输入，不包含重解析点、链接或越界路径。
- 每次运行独立隔离，新建可丢弃工作副本并使用内核分配的备用端口，源目录与原始资料只读。
- 相对 `path` 可安全解析，相对 `uri` 或 `model_dir` 无效，`model_dir` 须位于工作副本的 `models` 下，回放固定 `session_id=None`。
- 同一查询在 N 次独立重启中的 `recall@8`、`miss_seed`、`honest-empty`、`rank`、`tokens_used` 漂移必须为 0。每 run 记录基线哈希，不一致即 `INVALID_RUN`。p95 仅作诊断，不参与漂移判定。

## 4. 判据、反刷分与性能

- B1（`miss_seed` 1/1）与 B3（`honest-empty` 100%）是已批准的纪律判据，始终强制且无开关。B2 `recall@8`（提议 0.80）、B4 噪声界（提议 0.20）、离散界（提议 0.10）、N（提议 3）、p95 比值（提议 1.5）可经 `--thresholds` 覆盖，仍未批准。
- 只有 `holdout=true` 的样本参与门槛判定，`seen-only` 子集不能触发 PASS。`ingestion_verified=false` 样本不进 B2 分母，并在报告中单列 diagnostic。
- 报告为追加式 JSONL，逐条含 `holdout/seen/ingestion_verified/hit/rank/tokens_used` 与整集判定。每次冷启动使用新的可丢弃副本，不把历史副本当 golden 数据覆盖。

## 5. 运行手册

在仓库根执行，选择独立、离线、可丢弃的只读副本作为 `$source`，后续命令使用唯一临时目录。

```powershell
$source = "C:\offline\mnemoseed-a1-input"
$tmp = (New-Item -ItemType Directory -Path (Join-Path $env:TEMP ("mnemoseed-a1-" + [guid]::NewGuid().ToString("N")))).FullName
$pin = Join-Path $tmp 'pin.json'
$copyOutput = uv run python -m mnemoseed_local.eval.realcorpus_recall copy --source $source --temp-root $tmp --pin $pin
if ($LASTEXITCODE -ne 0) { throw "copy failed" }
$corpusHome = ($copyOutput | ConvertFrom-Json).corpus_home
if ([string]::IsNullOrWhiteSpace($corpusHome)) { throw "corpusHome 为空" }
uv run python -m mnemoseed_local.eval.realcorpus_recall verify --home $corpusHome --pin $pin
if ($LASTEXITCODE -ne 0) { throw "verify failed" }
uv run python -m mnemoseed_local.eval.realcorpus_recall run --home $corpusHome --temp-root $tmp --pin $pin --queries docs/zh/eval/realcorpus-recall/queries-v1.json --out (Join-Path $tmp 'report.jsonl')
```

始终显式给出 --source 或 --home，默认源均为个人 home，须避免。报告 --out 可指向输入之外的任意安全路径，不要求位于临时目录内。

不安全目的地拒绝写入。无效运行在报告路径安全时恰好追加一条 UNKNOWN 并以非零状态退出，满足契约的 PASS 退出 0。

## 6. 测试与复现

使用本地临时目录夹具运行 `uv run pytest -q tests/test_eval_realcorpus_recall`，不需要真实 daemon 或 live home。输入校验与无效运行回归见 `test_input_verification.py` 与 `test_runner_invalid_run.py`。
## 7. 实测记录（2026-11-22）

| 项 | 值 |
|---|---|
| 源 | `~/.mnemoseed-local`（只读；评测只写临时目录） |
| 副本文件数 | 53,005 |
| 副本字节 | 5,815,055,472（≈5.42 GiB） |
| 复制耗时 | 113.01 s |
| 四要素全树哈希耗时 | 429.85 s（一次性） |
| `corpus_manifest_sha256` | `f3e1761be065c9a34a36f0a378be9e16ccd613b8d94f065d71352ea20f858153` |
| `config_sha256` | `87146bcb0368e566ab13adde72a1744536f0a045fa40e3c96232672c212e5505` |
| `embedder_model_version` | `bge_m3_onnx@7e3d169cca88c313`（真 bge-m3 模型产物哈希） |
| `code_revision` | `d6808f47f75d0e33b6fffc3e57c1df44527a0dfa` |

miss seed 的 `target_chunk_id`（从副本直读，非编造）：
`039d7d239382480ea5108d76b389c3f8`（主目标，`target_content_sha256=27b85db34c54e94373005243a823bf934c6ca2438a24731b22e64fc10505f791`）、
`16ece6f0d7cb45aba8e7198b3b001a0c`、`51318607b0eb42009b9797ab03fc0faa`。
诊断记录只给出分数，故草案以副本中真实执行态 chunk 作为待 owner 确认的候选，不冒充 owner 已冻结的精确 id。

诚实空负样本探针的「无对应记忆」经副本全表扫描确证：氦三/量子退火/南极/冰淇淋均 0 命中。

## 8. Phase B 离线实测（2026-12-20）

被测提交 `5c27cd11c56e4e29754d67aeef9b620fc948d795`。A1 三次独立冷启动运行总体 `FAIL`，无执行错误。B1 三轮成功轮数为 0/3，B2 每轮 Recall@8 为 0/2，B3 空结果正确率最低为 0.5，要求为 1，B4 噪声比例护栏与 P95 均未批准，P95 为 `UNKNOWN` 且缺少延迟基线。输入披露、比对数值与限制见 [PRD-462 离线实测记录](../../prd/PRD-462-recall-foundations-v2.md#离线实测记录-2026-12-20)。仅诊断，不改变 v1 范围，不作签署、D3 放行、排序或发布结论。
