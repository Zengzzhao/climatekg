# 旧基线的候选抽取与独立取证

当前入口每篇先发出 3 次候选抽取请求。

1. 用与新流程相同的 V5 提示词 A 联合抽取论文信息、指标实体清单及属性。
2. 用 V5 提示词 B 结合原文独立核验 A 的输出。
3. 使用 [V6 关系抽取提示词](../../relation_extraction_v6.md) 基于审核后的清单一次抽取全部 8 种关系。该轮模型只输出三元组，候选和实体清单一并保存到 `01_direct_extraction.json`。

随后执行旧本体检查。独立取证 Agent 对每条通过的候选发一次请求，输入固定三元组和论文全文。模型的摘录存入 `evidence` 字符串数组，允许返回空数组。完整取证结果保存为 `02_relation_evidence.json`。

`evidence_agent.py` 发送的系统提示词为：

```text
给定论文全文和一个固定的候选三元组，请摘录能够共同支持该关系的原文。
只返回 JSON 对象 {"evidence": [...]}。每个元素逐字引用一处连续原文，
不同位置的引文分别保存。找不到支持该关系的原文时，返回 {"evidence": []}。
```

新流程由后续检索提供关系证据。两边使用同一套结构化指标字段，局限性的逐字原文保存在 `evidence_sentences` 数组。`--entity-constrained-relations` 为兼容旧命令保留，当前始终约束实体清单。

启动器校验并隔离加载 `frozen/` 的 8 个历史模块，沿用旧本体及阶段统计，接入共享抽取。取证后逐条将引文分别与全文匹配，默认阈值为 80。共享 Validator 按八类关系的成立条件核对候选和联合证据，每条送验候选判断一次并保存 `valid` 或 `invalid`。共享 Evaluator 独立复评。当前协议为 `unified_legacy_ontology_then_evidence`。

```bash
.venv/bin/python extraction/experiments/migrated_baseline/run.py --check-only
.venv/bin/python extraction/experiments/migrated_baseline/run.py \
  --backend zrshuiwu --model deepseek-v4.1-flash-1017-b --thinking disabled \
  --extract-only --markdown "/path/to/full.md" --output reports/old_extract_only_run1
```

`--extract-only` 在保存关系候选后结束。`--evidence-only` 在保存独立取证结果后结束。固定候选对照时，可读取新流程输出的候选快照，直接运行旧流程取证：

```bash
.venv/bin/python extraction/experiments/migrated_baseline/run.py \
  --backend zrshuiwu --model deepseek-v4.1-flash-1017-b --thinking disabled \
  --markdown "/path/to/full.md" --candidates "/path/to/new/01_direct_extraction.json" \
  --evidence-only --output reports/old_evidence_comparison
```

该命令复用候选及其顺序，仅对本体检查通过的候选各运行一次取证请求。若候选文件同目录的 `config.json` 记录了原文哈希，启动器会核对 Markdown 一致性。配对对照在取证后单独运行统一 Validator。见[固定候选对照步骤](../../README.md#固定候选与独立取证)。

完整运行省略这两个阶段开关。批量入口对每篇论文独立抽取候选，通过本体检查后再逐条取证。复用候选的 `--candidates` 是单篇参数。

服务商支持deepseek、vllm、zrshuiwu，凭据沿用各自配置，原服务商保留。见[接入说明](../../README.md#zrshuiwu-服务商接入)。

## 历史四请求协议

下表及 2026-11-05、2026-11-08 的记录对应历史四请求入口。

|项目|严格旧流程的行为|
|---|---|
|关系证据|只保留paragraph字符串，不新增evidence数组|
|指标详情evidence|恢复字符串，不是字符串数组|
|精确偏移标记|不新增evidence_exact_match、start、end等字段|
|证据核验|调用旧verify_evidence与旧模糊评分，默认阈值80|
|Validator|旧函数＋当前LEGACY_VALIDATION_PROMPT，启动器将其注入为VALIDATION_PROMPT，直接填入paragraph|
|Evaluator|旧函数＋当前EVALUATION_PROMPT，直接填入paragraph|
|多片段阅读附加说明|不注入，不调用multi_evidence_evaluation_prompt|
|本体及互斥|旧提交原逻辑，发生在Validator之前|
|验证后互斥门控|不执行|
|候选复核、检索、条件路径、选证、补检|均不执行|
|Evaluator筛选|不执行；保留规则仍为ontology_conformed AND evidence_validated AND valid|

2026-11-08：旧 Validator 使用用户提供的联合证据与辅助推理链验证提示词。旧流程没有生成或传入推理链，模板明确设置 `reasoning_chain` 为空，依据所给原文验证。专用模板位于 `extraction/prompts_zh.py` 的 `LEGACY_VALIDATION_PROMPT`；启动器注入后的模板照常保存到实验的 `injected_prompts.json` 并记录哈希。

2026-11-05提示词同步：旧关系任务 `KG_LINKING_PROMPT` 已加入与新候选任务逐字一致的“主动检查局限与对应能力”及“发现来源继承标签后仍须检查 improves_on”指令，并在任务开头显式提醒同一有向指标对的 variant_of／derived_from 互斥。两组原本就共享互斥关系定义；此次没有修改旧本体阶段的互斥实现。新流程的 `CANDIDATE_RELATIONS_PROMPT` 保持原样，关系与局部字符串证据联合输出等接口差异仍然存在。提示词版本已改变，后续实验请使用新输出目录，不能混入此前完成的50篇批次继续运行或回写历史结果。

## 命令

无API预检查：

```bash
.venv/bin/python extraction/experiments/migrated_baseline/run.py --check-only
```

输出会列出当前模式、关系证据数组格式和 8 个冻结模块的源码哈希。

完整运行单篇：

```bash
.venv/bin/python extraction/experiments/migrated_baseline/run.py \
  --markdown "/path/to/full.md" --output reports/old_full_run1
```

支持旧入口的 model、validator-model、evaluator-model、base-url、thinking、max-tokens、threshold、date、paper-id 配置。当前关系提示词由共享抽取入口组装，实际请求保存在 `api_calls/`。历史命令中的 `--no-local-formula-completion` 仍可传入。每次实验使用新输出目录。

## 输出及旧结果解释

- `01_direct_extraction.json` 保存取证前的候选，`02_relation_evidence.json` 保存独立取证结果，本体未通过的候选保留空证据数组。
- 完整运行另保存 `extracted_papers`、`ontology_conformed_papers`、`evidence_validated_papers`、`validated_papers`、`evaluated_papers` 和阶段统计表。各阶段按日期与论文 ID 存放。
- `summary.json` 记录候选抽取和取证请求数。完整运行还记录阶段统计表与最终文件的路径，并在 `final_graph.json` 保存保留关系和证据。
- `base_commit_code/` 保存冻结源码，`launcher_code/` 保存本次使用的启动器和取证 Agent 源码，`api_calls/` 保存实际请求与响应。

现有 `reports/migrated_baseline_2026-11-04/paper_001_run1` 的12指标、15候选、13保留、13认可结果保持不变。该轮使用的是上一版“旧骨架＋数组封装＋当前验证后互斥”适配入口，不得改称严格旧流程结果，也不能通过删掉JSON字段将其追溯变成新实验。

端到端对照可以分别完整运行两组。比较取证方法时，采用前文的固定候选、独立取证和统一 Validator 设置，并记录模型、提示词和预算。

基线代码和清单集中在本目录，配置使用 `extraction/.env`。共享 Validator 的八类关系提示词来自 [`semantic_prompts.py`](../../semantic_prompts.py)，实际使用的系统提示词保存在 `injected_prompts.json`，判定请求和响应保存在 `api_calls/`。支持直接运行 `run.py` 或执行 `python -m extraction.experiments.migrated_baseline`。

## 验证

当前流程已用模拟响应核验共享关系请求、逐条取证、固定候选复用、空证据处理及旧基线完整运行。历史隔离版本曾用离线测试检查四请求顺序、字符串证据和模块恢复；这些记录对应当时的代码和输出格式。

常规命令行分别启动新旧流程时，各自处于独立Python进程；旧代码的临时模块绑定只作用于旧进程。不要在同一Python解释器内多线程并发调用legacy_runtime和新流程，因为模块绑定替换不是线程隔离。两边共同读取当前提示词和服务配置，之后主动修改共享提示词会影响后续两组实验，应以保存快照固定比较版本。

## 批量运行一年目录下的论文

`batch.py`扫描input-root的直接子目录，每个 `<论文标题>/full.md` 运行一次。2026-11-05本地扫描2024目录得到291篇，缺失／空full.md及完全相同全文均未发现。每篇以相对路径哈希生成独立paper_id，不能使用共同文件名full作为全批唯一编号。

先只查看清单，不调用API、不创建输出目录：

```bash
.venv/bin/python extraction/experiments/migrated_baseline/batch.py \
  --input-root '/Users/zengzizhao/Desktop/毕设论文/数据集md/2024' \
  --output reports/legacy_separate_evidence/2024_all \
  --dry-run
```

去掉 `--dry-run` 正式串行处理全部论文：

```bash
.venv/bin/python extraction/experiments/migrated_baseline/batch.py \
  --input-root '/Users/zengzizhao/Desktop/毕设论文/数据集md/2024' \
  --output reports/legacy_separate_evidence/2024_all
```

如需先试跑3篇，增加 `--limit 3` 并改用独立的2024_smoke目录；全量批次不要使用这个试跑目录。

- 每篇启动独立 Python 子进程，调用本目录 `run.py` 完成候选抽取、独立取证和后续验证。批量按论文串行运行。
- manifest.json记录输入路径、论文标题、全文哈希、固定模型与源码／提示词哈希。旧单篇开发实验不自动混入新批次，全量批次会重新处理包含第一篇在内的全部清单。
- 完成一篇立即更新batch_summary.json与report.md。各论文完整输出位于papers/<paper_id>/attempt_001/，日志位于同一论文目录下attempt_001.log。
- 中断后执行相同命令，跳过status和summary均完成的论文，再处理尚未开始项。不是在单篇内部恢复到某个模型请求；严格旧入口没有这种续跑行为。
- 失败或中断项默认保留，不自动反复发送。确认后可在相同命令末尾增加 `--retry-failed`，从头重试失败论文，写入attempt_002等新目录，保留原失败记录。始终跳过成功论文，不按C_triplet挑选较好的重复结果。
- 同一输出目录不允许并发启动两个批次。输入、模型、代码或提示词改变时拒绝混合续跑，改用新目录。批次运行期间也不要编辑共享源码或提示词。
- 例外仅限batch.py自身的调度／汇总修复：其余单篇实现、提示词、模型参数及论文清单必须保持一致，才能续跑；原manifest不回写，修改记录另存orchestrator_revisions.json，源码另存orchestrator_snapshots。不能据此放宽算法或提示词版本约束。
- report.md和batch_summary.json仅汇总已完成论文，C_triplet使用认可关系数／保留关系数的池化比例，不取论文百分比平均；失败不算作关系为假，也不计算人工召回率。存在未完成论文时，进度报告不是完整语料结果，程序结束返回非零状态。
- 运行期间终端显示开始／完成进度，完整模型日志保存在每篇log中。

历史批量测试覆盖同名 `full.md` 编号、离线预览、已完成项跳过、配置变化检测、池化统计和中断记录。2026-11-05 的历史批次曾离线恢复为完成 1 篇、待处理 290 篇。该批次的结果属于当时的流程版本。

## 先处理前50篇，后续在同目录扩展

使用新增的 `--stop-after 50`，保留完整291篇manifest，只限定本次调度范围。前N篇按论文文件夹名稳定排序，不是随机抽样；已完成论文计入前N篇，不会额外再运行N篇。

```bash
.venv/bin/python extraction/experiments/migrated_baseline/batch.py \
  --input-root '/Users/zengzizhao/Desktop/毕设论文/数据集md/2024' \
  --output reports/legacy_separate_evidence/2024_all \
  --stop-after 50
```

使用相同输出目录时，会跳过本批次前 50 篇内已完成的论文。失败项通过 `--retry-failed` 重新尝试。

- 前50篇汇总：first_50_summary.json、first_50_report.md，包含本范围的阶段C_triplet及逐篇清单。
- 全批进度：batch_summary.json、report.md，仍反映完整291篇。
- 当前范围全部完成即正常结束；终端current_scope.complete及first_50_summary.json中的complete表示前50篇是否完成，顶层batch_summary.json中的complete仍表示完整291篇是否完成。
- 后续改为 `--stop-after 100` 会处理前100篇中未完成的论文；去掉参数则扩展至全清单。不改变原manifest，不重跑已成功论文。输入、模型、提示词和单篇代码仍必须相同。
- 原 `--limit` 会截断实验清单，只适合独立试跑目录，不支持在同目录扩展；它与stop-after不能同时使用。
- 参数必须为正整数；超过清单长度时处理全部已有论文。先加dry-run可查看本次计划。

历史调度测试覆盖逐步扩大处理范围、跳过已完成项、清单一致性和限定范围的离线预览。

## Validator 送验条件

默认仅将 `ontology_conformed=true` 且 `evidence_validated=true` 的关系送入共享 Validator。未送验记录标记 `validator_called=false` 和 `not_sent_prior_filters`，归入跳过数。单篇及批量入口可传 `--ungated-validator` 让全部候选各判断一次。`summary` 与 `batch_summary` 记录实际送验、通过、拒绝和跳过数。

2026-11-12 的历史版本仍使用冻结抽取实现和 `paragraph`。当前运行配置记录共享 Evaluator 的源码校验值，评估结果写入 `eval`。
