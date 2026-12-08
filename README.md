# ClimateKG

ClimateKG 是一个面向气候科学论文的本体引导知识图谱项目。AACL 2026 发布版以 ESGF 数据集元数据、CMIP6 受控词表、GCMD 关键词和 GeoNames 为基础，将论文中经过本体检查、证据核验、LLM 验证和实体对齐的关系写入图谱。仓库也提供独立的科学计量抽取流程，从 Markdown 论文中抽取指标、关系及其原文证据。

## 目录

| 路径 | 用途 |
| --- | --- |
| [`data_get/`](data_get/) | 用 MinerU 将本地 PDF 转成 Markdown 和配图，核验转换结果 |
| [`extraction/`](extraction/) | 科学计量抽取、证据检索、Validator、Evaluator 和批量调度 |
| [`extraction/experiments/migrated_baseline/`](extraction/experiments/migrated_baseline/) | 使用冻结源码和当前提示词的科学计量旧流程对照 |
| [`extraction/experiments/climate_baseline/`](extraction/experiments/climate_baseline/) | 原气候论文抽取、证据核验和实体对齐工具 |
| [`kg_create/`](kg_create/) | 气候图谱构建、Neo4j 导入和 RDF 导出 |
| [`data/`](data/) | 发布版图谱、逐论文流水线结果和论文元数据 |
| [`scripts/`](scripts/) | 发布数据解包和可选的模型服务诊断 |

## 环境配置

从仓库根目录执行。项目依赖以 Python 3.10 为基准。已有 `.venv` 时可直接激活。

```bash
python3.10 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
```

首次配置科学计量流程时，将 [`extraction/.env.example`](extraction/.env.example) 复制为 `extraction/.env`。新旧流程均支持 `--backend deepseek`（含 [CUC](extraction/README.md#cuc模型api接入)）、[`vllm`](extraction/README.md#vllm-服务商接入) 和 [`zrshuiwu`](extraction/README.md#zrshuiwu-服务商接入)（默认，模型 `deepseek-v4.1-flash-1017-b`），分别读取 `DEEPSEEK_*`、`VLLM_*` 和 `ZRSHUIWU_*` 配置。基址填到 API 根路径，不加 `/chat/completions`。

`python extraction/check_api.py` 会向默认服务发送两条请求，检查 JSON 抽取和二元标签接口。可用 `--backend` 指定其他服务。[vLLM 专用诊断](scripts/README_vllm.md)和[中转服务探测](scripts/probe_zrshuiwu.py)不参与正式抽取。

## PDF 转 Markdown

如果只运行 MinerU，可单独安装 `data_get/requirements.txt` 中的依赖。MinerU 读取 `MINERU_TOKEN`、`MINERU_API_TOKEN` 或 `data_get/.mineru-token`。先加 `--dry-run` 确认输入范围，再去掉该参数执行。脚本按论文保存 Markdown 和配图，在输出根目录的 `.mineru/` 下记录进度。

```bash
bash data_get/run_mineru.sh \
  --input /path/to/pdfs --output /path/to/markdown \
  --year 2024 --limit 3 --dry-run
```

对已完成的年份，可运行下方命令核对 PDF、Markdown 和图片引用。需要保存逐篇报告时加 `--report <文件路径>`；历史核验报告不随仓库提供。更多选项见 [MinerU 使用说明](data_get/README.md)。

```bash
python data_get/verify_mineru_output.py \
  --input /path/to/pdfs --output /path/to/markdown --year 2024
```

## 科学计量抽取

### 单篇

```bash
python extraction/extract_md_deepseek.py \
  --markdown /path/to/paper/full.md \
  --paper-id paper_001 --output-root reports/scientometrics_single
```

新旧流程使用相同的候选抽取过程。V5 联合抽取论文标题、DOI、原文摘要和结构化指标实体，随后独立复核。第三次全文请求使用 [V6 关系抽取提示词](extraction/relation_extraction_v6.md)，基于审核后的清单抽取八类关系及各自的子类型。`component_of` 仅抽取直接计算依赖。新旧流程均先做本体检查。对通过的候选，新流程检索原文片段，旧流程逐条发一次全文请求，将摘录存入 `evidence` 字符串数组。旧单篇入口可用 `--candidates` 复用已保存的候选。

新流程默认开启抽取推理。基础单篇入口可用 `--thinking disabled` 关闭，带完整记录的单篇和批量入口使用 `--extraction-thinking disabled`。各单篇入口的 `--extract-only` 在关系候选保存后结束。新流程默认使用本地 BGE 检索模型，也可用 `--evidence-retrieval sparse` 选择稀疏检索。见[检索和分片说明](extraction/README.md#默认检索与语义分片)。

1. 本体检查核对候选的端点、关系类型和方向，并检查互斥：同一有向指标对的合法候选同时含有 `variant_of` 和 `derived_from` 时，两条均标记为本体冲突，不进入关系证据检索与 Validator。
2. 新流程按完整句子、带引导文字和变量定义的公式块、整表分片。默认 RCEC 使用方案 2，对每个关系条件融合结合辅助线索的 BM25 和 BGE 排名，按证据单元得分与连贯奖励做束搜索，保留至多 24 条路径。按路径顺序去重后，每条候选首轮输出至多 12 个原文单元。模型随后联合选择最多 6 段核心证据，并可从检索池补齐最多 2 段相邻上下文。证据数组非空且所有片段的 RapidFuzz 原文匹配得分均 ≥ 80 时，交给 Validator 核验。
3. 新旧流程共用 Validator，按候选关系对应的成立条件联合核查三元组和原文证据。新流程首次拒绝后最多根据 `missing_evidence` 和 `search_queries` 补检一次，从合并后的池中重新选证并复判。关系的 `evidence` 是对象数组，每项包含 `id`、`section`、`text`、`start`、`end`。分片与选证直接取原文；`text == markdown[start:end]` 的严格检查仅用于审计，不作为模糊匹配之外的通过条件。每轮检索、选证和验证记录在 `evidence_completion.trace` 中。
4. 关系保留要求 `ontology_conformed`、`evidence_validated`、`valid` 均为 `true`。Evaluator 独立复评全部候选，`eval` 只用于统计。

单篇入口在 `<output-root>/<stage>/<date>/<paper-id>.json` 保存五个阶段的快照，并在 `<output-root>/reports/<date>/<paper-id>/` 生成 `table3.json`、`table3.csv` 和 `table3.md`。阶段目录依次为 `extracted_papers`、`ontology_conformed_papers`、`evidence_validated_papers`、`validated_papers` 和 `evaluated_papers`。默认使用当天日期和 Markdown 文件名。运行时可用 `--no-relation-evidence` 切换到 Top-k 选证，或用 `--evidence-rounds 0` 关闭补检。`--validator-model` 和 `--evaluator-model` 可分别指定验证与评估模型。

### 批量与实验记录

批量入口扫描输入目录的直接子目录，每篇论文须包含 `full.md`。按目录名排序后逐篇启动独立子进程。先用 `--dry-run` 核对清单，去掉该参数即可运行。

```bash
python extraction/batch_extract.py \
  --input-root /path/to/markdown/2024 \
  --output reports/scientometrics_batch \
  --stop-after 5 --dry-run
```

`--stop-after` 保留全量清单，允许在同一批次扩大处理范围。已完成的论文会跳过，使用 `--retry-failed` 可为失败项新建尝试目录。输入、单篇代码、提示词或模型配置变化时使用新的输出目录。`--workers` 控制每篇内部验证和评估的并发数。

批次根目录保存 `manifest.json`、`batch_summary.json` 和 `report.md`。每篇的 `papers/<paper_id>/attempt_<编号>/` 保存阶段 JSON、`final_graph.json`、统计表、源码快照和 API 请求记录。批量实际调用 [`full_first_paper.py`](extraction/experiments/full_first_paper.py)，也可用该入口传入 `--markdown` 和 `--output`，单独处理一篇并保留同样的记录。示例中的 `reports/` 是本地输出目录，不是仓库附带的数据。详细参数见[抽取工程说明](extraction/README.md)。

`C_triplet` 按阶段计算，为该阶段剩余关系中 Evaluator 判为有效的比例。批次统计按关系条数汇总。该指标反映模型复评结果。

### RCEC 最终实验

方案 2 的参数在开发集冻结。测试集包含 338 篇论文和 2,432 条可评测关系。在 Top‑12 检索输出上，RCEC 的关系通过率和证据召回率分别为 **77.84%** 和 **65.96%**。最强基线 Hybrid + Rerank 为 **72.37%** 和 **59.64%**。复现命令、评价口径和 ABC 消融见 [RCEC 最终实验说明](extraction/README.md#rcec-最终实验)。

### 旧科学计量基线

旧基线完整运行会隔离加载 `cb2e962` 的 8 个冻结模块，沿用旧本体和原文模糊匹配。共享 Validator 对每条送验候选只判断一次，保存 `valid` 或 `invalid`。共享 Evaluator 独立复评。默认关闭实体、关系抽取和直接取证的模型推理，可用 `--thinking enabled` 开启。完整运行和配对实验各用独立输出目录。见[旧基线说明](extraction/experiments/migrated_baseline/README.md)。

固定候选对照时，用新流程生成的 `01_direct_extraction.json` 作为共享候选。旧单篇入口加 `--candidates` 和 `--evidence-only`，先做本体检查，再为通过的候选取证并生成 `02_relation_evidence.json`，在原文匹配前结束。配对实验将两组证据交给同一个 Validator 单独判定。见[固定候选对照命令](extraction/README.md#固定候选与独立取证)。

```bash
python -m extraction.experiments.migrated_baseline --check-only

python -m extraction.experiments.migrated_baseline \
  --markdown /path/to/paper/full.md --output reports/legacy_single

python extraction/experiments/migrated_baseline/batch.py \
  --input-root /path/to/markdown/2024 --output reports/legacy_batch \
  --stop-after 5 --dry-run
```

## 气候图谱发布版

发布版覆盖 2,000 篇论文，分为 `2026-02-01`（1,007 篇）和 `2026-04-24`（993 篇）两个批次。论文报告 133,990 个图谱节点、755,308 条图谱关系，以及 39,964 条候选三元组中的 23,327 条保留关系。发布包包含逐论文判定和证据引文，论文 PDF 和解析后的全文需自行取得。

| 数据 | 位置 |
| --- | --- |
| 节点与关系的 JSON、Cypher 转储 | `data/kg/{nodes,edges}_20260622.{json,cypher}.gz` |
| 各阶段的逐论文 JSON 及实体对齐结果 | `data/pipeline_outputs/` |
| OpenAlex 论文元数据 | `data/papers/` |

### 解压与统计

```bash
./scripts/unpack_data.sh
python extraction/stats.py --date 2026-02-01
python extraction/stats.py --date 2026-04-24
python extraction/experiments/stage_ablation.py
```

解压脚本把阶段文件放入 `extraction/output/`、论文元数据放入 `extraction/papers/metadata/`，图谱转储放入 `kg_create/neo4j/`。阶段统计和消融直接读取发布的判定字段，可离线运行。原始气候抽取和实体对齐入口见[气候工具说明](extraction/experiments/climate_baseline/README.md)，KARMA 对比脚本位于 [`extraction/experiments/karma/`](extraction/experiments/karma/)。

### Neo4j 导入

`upload_neo4j.py` 会清空目标数据库中的节点和关系，再从 Cypher 文件重建。请使用空库或专门的重建库。脚本从环境读取 `NEO4J_URI`、`NEO4J_USER` 和 `NEO4J_PASSWORD`，默认地址为 `neo4j://localhost:8687`。解压后从 `kg_create/` 运行。

```bash
cd kg_create
python upload_neo4j.py --date 20260622
```

## 许可证与引用

代码采用 [MIT](LICENSE)。发布数据采用 [CC BY 4.0](DATA_LICENSE.md)，上游数据各自适用其许可条款。

```bibtex
@inproceedings{acharya2026climatekg,
  title     = {Ontology-Guided Knowledge Graph Construction from Structured Metadata and Climate Science Publications},
  author    = {Acharya, Aayush and Zhang, Qi and Dragut, Eduard and Latecki, Longin Jan},
  booktitle = {Proceedings of AACL 2026},
  year      = {2026}
}
```
