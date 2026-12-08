"""Extract knowledge from supplied Markdown with DeepSeek and verify its evidence locally."""
import argparse
import datetime as dt
import json
import os
from pathlib import Path
import re

from dotenv import load_dotenv
from llm_backend import add_backend_argument, configure_backend, openai_client as OpenAI
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, model_validator
from pydantic_core import PydanticUseDefault
from typing import Annotated, Literal, TypeVar

from prompts_zh import SYSTEM_INSTRUCTION
from scientometrics_ontology import annotate_scientometrics
from evaluation_agent import evaluate_data
from relation_evidence import collect_data
from evidence_schema import match_units
from triplet_metrics import table3, markdown_table, write_report
from entity_names import normalize_inventory, canonical_spelling

SCRIPT_DIR = Path(__file__).resolve().parent
RELATION_EXTRACTION_PROMPT_PATH = SCRIPT_DIR / "relation_extraction_v6.md"
RELATION_EXTRACTION_PROMPT = RELATION_EXTRACTION_PROMPT_PATH.read_text(encoding="utf-8")


class ExtractionModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


def use_default_if_null(value):
    if value is None:
        raise PydanticUseDefault()
    return value


Attribute = TypeVar("Attribute")
OptionalAttribute = Annotated[Attribute, BeforeValidator(use_default_if_null)]


class FormulaVariable(ExtractionModel):
    description: OptionalAttribute[str] = ""

    @model_validator(mode="before")
    @classmethod
    def normalize_description(cls, value):
        return {"description": value} if isinstance(value, str) else value


class Computation(ExtractionModel):
    explanation: OptionalAttribute[str] = ""
    formula: OptionalAttribute[str] = ""
    variables: OptionalAttribute[dict[str, FormulaVariable]] = Field(default_factory=dict)


class Limitation(ExtractionModel):
    limitation_type: OptionalAttribute[str] = ""
    content: OptionalAttribute[str] = ""
    evidence_sentences: OptionalAttribute[list[str]] = Field(default_factory=list)


class IndicatorEntity(ExtractionModel):
    name: str
    aliases: OptionalAttribute[list[str]] = Field(default_factory=list)
    description: OptionalAttribute[str] = ""
    definitions: OptionalAttribute[str] = ""
    computation: OptionalAttribute[Computation] = Field(default_factory=Computation)
    limitations: OptionalAttribute[list[Limitation]] = Field(default_factory=list)


class PaperInventory(ExtractionModel):
    title: str
    doi: str | None
    abstract: str
    entities: list[IndicatorEntity]


class RelationCandidate(ExtractionModel):
    source_entity_instance: str = Field(alias="source_entity")
    source_entity_type: Literal["Paper", "Indicator"]
    relation: str
    target_entity_instance: str = Field(alias="target_entity")
    target_entity_type: Literal["Indicator"]


class PaperRelation(RelationCandidate):
    source_entity_type: Literal["Paper"]


class IndicatorRelation(RelationCandidate):
    source_entity_type: Literal["Indicator"]


class Proposes(PaperRelation):
    relation: Literal["proposes"]
    proposal_type: Literal["first_proposal", "naming", "formal_definition", "redefinition"]


class Modifies(PaperRelation):
    relation: Literal["modifies"]
    modification_type: Literal["formula_extension", "normalization", "weighting", "time_window_change",
                               "object_transfer", "parameter_adjustment", "other"]


class Applies(PaperRelation):
    relation: Literal["applies"]
    application_type: Literal["empirical_analysis", "case_study", "evaluation_practice", "comparison",
                              "validation", "other"]


class VariantOf(IndicatorRelation):
    relation: Literal["variant_of"]
    variant_type: Literal["normalized_variant", "weighted_variant", "time_window_variant", "object_specific_variant",
                          "parameter_variant", "other"]


class DerivedFrom(IndicatorRelation):
    relation: Literal["derived_from"]
    derivation_type: Literal["formula_based", "conceptual", "methodological", "framework_based", "other"]


class ImprovesOn(IndicatorRelation):
    relation: Literal["improves_on"]
    improvement_target: Literal["field_bias", "career_length_bias", "robustness", "interpretability",
                                "comparability", "validity", "other"]


class AlternativeTo(IndicatorRelation):
    relation: Literal["alternative_to"]
    comparison_basis: Literal["same_object", "same_function", "same_application_context", "same_data_source", "other"]


class ComponentOf(IndicatorRelation):
    relation: Literal["component_of"]
    component_role: Literal["input_metric", "sub_indicator", "weighting_component", "normalization_component", "other"]


Relation = Annotated[
    Proposes | Modifies | Applies | VariantOf | DerivedFrom | ImprovesOn | AlternativeTo | ComponentOf,
    Field(discriminator="relation"),
]


class RelationExtraction(ExtractionModel):
    relations: list[Relation]


RELATION_SUBTYPE_FIELDS = {
    "proposes": "proposal_type",
    "modifies": "modification_type",
    "applies": "application_type",
    "variant_of": "variant_type",
    "derived_from": "derivation_type",
    "improves_on": "improvement_target",
    "alternative_to": "comparison_basis",
    "component_of": "component_role",
}


def request_stage(client, model, text, max_tokens, thinking, stage, schema, instructions,
                  context=None, *, context_heading="当前论文信息、实体与属性（仅用于身份约束和原文定位，不能代替原文关系证据）："):
    """每个任务使用独立请求与 Schema，共享同一份论文原文。"""
    print(f"正在抽取[{stage}]：model={model}, max_tokens={max_tokens}, "
          f"thinking={thinking}, 输入字符数={len(text)}", flush=True)
    stage_context = ""
    if context is not None:
        stage_context = context_heading + "\n" + json.dumps(context, ensure_ascii=False) + "\n\n"
    response = client.chat.completions.create(
        model=model,
        temperature=0,
        response_format={"type": "json_object"},
        max_tokens=max_tokens,
        extra_body={"thinking": {"type": thinking}},
        messages=[
            {"role": "system", "content": SYSTEM_INSTRUCTION
             + json.dumps(schema.model_json_schema(), ensure_ascii=False)
             + "\n本次仅执行以下任务，只返回本次 Schema 指定的字段：\n" + instructions},
            {"role": "user", "content": stage_context + "论文 Markdown 原文：\n" + text},
        ],
    )
    choice = response.choices[0]
    print(f"模型已返回[{stage}]：finish_reason={choice.finish_reason}, usage={response.usage}", flush=True)
    if choice.finish_reason != "stop":
        raise ValueError(
            f"Extraction incomplete: stage={stage}, finish_reason={choice.finish_reason}, "
            f"model={model}, max_tokens={max_tokens}. 输出未保存；请检查该阶段输出预算。"
        )
    return schema.model_validate_json(choice.message.content or "").model_dump()


RELATION_LABELS = tuple(RELATION_SUBTYPE_FIELDS)


INVENTORY_REQUESTS = 2
EXTRACTION_REQUESTS = INVENTORY_REQUESTS + 1


INVENTORY_PROMPT = r"""# 提示词 A：基于证据准入的科研指标抽取

## 一、任务与边界
给定一篇 Scientometrics 论文的正文（含可读取的表格、公式、图注），只抽取论文**实际提出、使用或实质比较的科研计量/科研评价指标**，实体类型统一为 `Indicator`，同时提取论文信息和下文所列的指标属性。关系由后续任务抽取。

**指标不是“出现在科研论文中的数字”，也不是“用于研究科研问题的任何方法得分”。** 在本任务中，科研指标必须把科研活动/科研产出/知识结构/科研影响等属性作为**被测量对象**；不能因为算法的输入是论文、目标是评价机构、结果为数字，就自动将算法性能、方法计算分量或通用决策评分视为科研计量指标。

**准入标准偏重精确率**：若无法从本论文原文确定候选对象的科研测量含义或独立身份，暂不输出；不要凭常识或名称猜测。禁止从本提示词的例子中添加输入论文未提及的指标。

## 二、内部先分类，再考虑是否输出
对每个候选名，先按其**在本文中的具体作用**分为以下角色。以下角色用于内部判定，**不要写入最终 JSON**：

| 角色 | 含义 | 是否输出 `Indicator` |
|---|---|---|
| `BIB_METRIC` | 对科研产出、引用影响、学术传播、科研合作、学科结构、新颖性等对象进行独立测量的指标 | 符合准入条件则输出 |
| `BASIC_BIB_MEASURE` | 对科研对象的数量、比率、均值、增长率、时长等进行清楚定义的基础测度 | 符合准入条件则输出 |
| `METHOD_EVAL` | 用于评估预测、分类、检索、推荐、主题模型、算法稳定性、排名一致性等**方法表现**的评价量 | 不输出 |
| `METHOD_OUTPUT` | 通用统计/决策/分析方法产生的权重、相似度、偏好值、关联度、排序中间分数 | 原则上不输出；仅在论文明确将其独立定义为科研测度时重新审核 |
| `FORMULA_COMPONENT` | 独立指标公式内的概率、分量、参数、系数、分母、下标、时间窗口等 | 不输出 |
| `CONCEPT_OR_ENTITY` | 概念、研究主题、申请人、专利族、引用关系、排名列表或平台名称 | 不输出 |
| `NON_SCIENTOMETRIC` | 测量一般社会经济发展或其他非科研属性的指标，即使被用作控制变量 | 不输出 |

**角色优先原则**：如果同一术语在本文中仅用于评估模型性能，则归 `METHOD_EVAL`，即使它也可能出现在科研计量研究中；只有原文另外定义了其**针对科研现象的独立测度用途**，才将该用途视为新的候选进行审核。

## 三、科研指标的“三重准入证明”
每个准备输出的候选必须同时满足三项，且每项都能够在原文中找到支持；只要有一项不成立，就不输出。

1. **科研对象证据（Target）**：能用一句话回答“**测量的是科研世界中的什么属性？**”例如论文被引影响、作者科研产出、期刊影响、科研主题占比、学术传播触达、科研合作网络位置、研究知识新颖性。注意：**“算法处理科研论文”不是测量科研世界属性**。
2. **可解释测度证据（Measure）**：原文提供数值所代表的**计量含义**（如篇数、次均引用、比例、影响得分、多样性、合作程度、科研相关时长），或对正式具名指标给出清楚的指标用途。不得凭一个 `score`、`index`、`rank`、`probability`、`number` 字样推断。
3. **独立指标证据（Independence）**：该量在原文中被作为**可独立解释的科研测度**提出、使用、报告或实质比较；而不是仅为了求得另一指标而暂时计算的公式组件、模型评价分数、通用决策步骤或数据字段。正式的基准科研指标若被正文实质比较，即使原文未重新给出公式，也可纳入。

**证据强度规则**：
- 正式具名指数：至少要有正文中的科研测量用途、定义、公式解释或实质比较之一；只有参考文献标题、名单式罗列或未解释的缩写不够。
- 基础统计测度：正文或表头、图注须明确“统计的科研对象 + 数量/比例/均值等含义”，如 `Number of citations`；不强制每项都给独立公式。
- 论文提出的新指标：必须有明确测量目标以及独立解释含义；缺少公式可保留，但仅有缩写/变量说明不能保留。
- 不得通过更改名称来创造资格：`Patent family` 不可擅自转换成 `Patent family count`，`Novelty` 不可擅自转换成 `Novelty score`。
- 如果只知道它参与计算，却无法解释该量本身对科研世界测量了什么，则不输出。

## 四、易错边界：判定依据是用途，不是字符串
- 主题模型/检索系统的 `Perplexity`、`Topic coherence`、`Recall@N`、`NDCG`、`Average hit rate`、排名一致性检验的相关系数或 `Average Overlap`：如用于评价**算法/方法**，排除。论文研究对象是科学文献也不改变这一点。
- 通用多准则方法中的 `Grey relational grade`、`PROMETHEE preference level`：若只是通用评价算法产生的关联度或偏好分数，**即使应用于大学/机构排名，也不默认成为科研计量指标**。只有原文明确将某最终结果命名、定义为独立的科研现象测度，并具有可解释的科研含义时，才可慎重保留。
- `Prior knowledge`、`Technology applicant`、`Patent family`、`Novelty`（泛称）以及 `Temporal period` 等概念/实体/时间范围，不是指标。社会发展指数作为科研产出的控制变量，也不是科研计量指标。
- `P_link1`、`P_link2`、`P_semantic`、`ai_t`、`ji_t` 等公式符号：仅有赋值/公式说明，不等于独立指标；若它们只是最终新颖性分数的内部要素，保留最终指标而不单列分量。**反之**，被原文正式定义的 `x_d-index`、`D^micro` 等符号形式的独立指数不能按外形误删。
- `Citation count`、`Publication count`、`Average citation count`、`Reference count`、`Mendeley readership`、正式学术影响指数、论文明确使用的科研网络中心性/学科多样性测度，都可属于科研计量指标；不要因为简单或通用而删除。
- RePEc 正式加权评价准则（例如不同作者权重、影响因子权重和引用年龄折减的 `Nb of Citations`）如在文中具有各自独立定义，分别保留；不要因其以 `Nb of` 开头而合并或过滤。
- `Spearman's rank correlation coefficient`、`Coefficient of variation`、`Jaccard index` 等**通用统计量**，不能只因用于科学计量论文就入库；只有原文赋予其直接测量科研属性的独立用途，才重新按三重准入审核。

## 五、抽取顺序（必须按此顺序，内部完成）
1. 发现候选名称；读取它出现处的完整句子、相邻定义、对应公式说明和表头/图注。
2. 先标记候选**当前在本论文中的角色**，按第二节过滤明显非指标对象。
3. 对剩余候选逐个核查 `Target + Measure + Independence`，找不到原文支持的直接放弃，不用推测补全。
4. **先做资格判定，后做名称规范化**；不要通过名称改写把概念升级为指标。
5. 通过准入后保留该指标，根据原文填写能确认的属性；缺失字段按第七节留空。
6. 最终输出前，逐项反向追问：如果删去文中的模型、排名算法或公式主体，这个候选是否仍具有**独立、可解释的科研属性测量含义**？如果没有，则删除。这个反问用于检查独立性，不是排除所有依赖算法计算的正式科研指数。

## 六、规范化、证据与去重
- `name` 用标准名称或原文中最常用的名称；普通测度用首词大写、单数形式，如 `Citation count`、`Publication count`。
- 正式指数保留既有专名、大小写、版本及数学标记，如 `h-index`、`SCImago Journal Rank`、`x_d(FN)-index`。
- 原文明示的缩写、同义名称、原始符号写入 `aliases`；不得凭常识补别名。
- `Citation count` 与 `Average citation count` 是不同计量口径；同义且同口径的 `Number of citations` 可归并到 `Citation count`。
- 作者/时间窗口/数据集/下标的变化一般不单独建指标；若论文明确提出了不同计算定义的正式变体则分别建指标。
- 每个 `evidence` 必须是**输入论文逐字原文**，不得仅从提示词例子或外部知识复制。
- 一个指标只输出一次；不得因表格中的多次出现而重复创建。

## 七、最终输出
严格按给定 JSON Schema 输出 `title`、`doi`、`abstract` 和 `entities`。
- 论文：提取原文标题和摘要正文，摘要逐字摘录，不翻译、不总结。未找到标题或摘要时填空字符串。没有 DOI 时填 null。
- `description`：用原文信息概括指标用途、适用场景和历史背景。只写有依据的信息。
- `definitions`：用严谨简短的一句话定义指标，注明测量对象及必要的统计口径。
- `computation.explanation`：据原文总结计算思路、步骤和注意事项。
- `computation.formula`：用 LaTeX 或 Markdown 记录原文计算公式，保持数学含义及符号不变。
- `computation.variables`：以公式中的变量符号为键。每个变量的 `description` 解释它在该公式中的含义，原文未说明时填空字符串。
- `limitations`：记录原文针对该指标的局限或批评。每项包含具体的 `limitation_type`（如 bias、data_issue、validity_issue、time_issue，也可使用贴合原文的其他类别）、概括内容的 `content` 和支持该内容的逐字原文 `evidence_sentences` 数组。不补充外部批评。
- 指标通过准入即保留。对原文未提供的描述、定义、计算说明或公式填空字符串；无变量填 {}，无别名或局限填 []。各字段独立填写，例如有计算步骤但没有显式公式时，保留计算说明，公式填空字符串。
"""

INVENTORY_REVIEW_PROMPT = r"""# 提示词 B：独立核验器（用于第二次模型调用）

## 输入
你将获得：
1. 同一篇 Scientometrics 论文的原文；
2. 提示词 A 返回的 JSON。

## 任务
你是**保守的科研指标资格审核器**，不是重新扩充列表的抽取器。逐项验证输入 JSON 中的实体是否确实满足科研对象、可解释测度、独立身份三项准入条件，并检查原文证据。**只允许删除不合格实体、纠正规范化错误或删除不成立的属性，不新增候选指标，不新增原文没有的事实**。最后仅返回修正后的、与输入完全相同 Schema 的 JSON。

对每个实体分别审核：
- `Target`：原文是否证实它测量科研产出/影响/传播/知识结构/科研合作/科研创新等属性？如果只是评估算法表现、排名方法一致性或一般社会经济属性，则删除。
- `Measure`：原文是否赋予该量可解释的定量含义？如果只是概念、实体、平台、时间标签或泛称，则删除。
- `Independence`：原文是否把它独立定义、使用、报告或实质比较为科研测度？如果只是通用方法步骤、公式中间量、概率/权重分量或未经定义的变量，则删除。
- `Evidence`：至少存在支持指标资格的原文上下文；每项局限性的 `evidence_sentences` 都必须逐字来自原文并支持该局限。论文摘要也必须逐字摘录。分别核对各项属性的原文依据。只要指标符合准入条件就保留，缺少公式或其他属性时只将对应字段留空。

遇到含糊例子时不要依据名称作自动保留：`Recall@N`、`Average Overlap`、`Grey relational grade`、`PROMETHEE preference level`、`P_link1`、`Patent family` 等只有在论文中确立了独立科研测度身份时才可能保留。无证据应删除。不要误删 `Citation count`、`h-index`、`Rao-Stirling diversity index`、正式 RePEc 加权指标等具备科研测度证据的对象。

完成审核后，保证 `entities` 中每个指标只出现一次，保留有原文依据的规范名称和别名。**只输出修正后的合法 JSON**。
"""


def source_excerpt(excerpt: str, markdown: str) -> str:
    """Recover original spacing when a model collapses Markdown line breaks."""
    if not excerpt.strip():
        return ""
    if excerpt in markdown:
        return excerpt
    pattern = r"\s+".join(re.escape(word) for word in excerpt.split())
    match = re.search(pattern, markdown)
    return match.group() if match else ""


def extract_inventory(client, model: str, text: str, max_tokens: int,
                      thinking: str = "enabled") -> dict:
    """Extract an inventory and have a fresh request audit it against the paper."""
    draft = request_stage(client, model, text, max_tokens, thinking,
                          "论文信息、指标清单与属性", PaperInventory, INVENTORY_PROMPT)
    inventory = request_stage(client, model, text, max_tokens, thinking,
                              "实体独立核验", PaperInventory, INVENTORY_REVIEW_PROMPT, draft,
                              context_heading="提示词 A 返回的 JSON：")
    inventory["abstract"] = source_excerpt(inventory["abstract"], text)
    for entity in inventory["entities"]:
        limitations = []
        for limitation in entity["limitations"]:
            excerpts = [source_excerpt(sentence, text) for sentence in limitation["evidence_sentences"]]
            evidence = list(dict.fromkeys(excerpt for excerpt in excerpts if excerpt))
            if evidence:
                limitations.append(dict(limitation, evidence_sentences=evidence))
        entity["limitations"] = limitations
    return inventory


def pipeline_inventory(inventory: dict) -> dict:
    """Map the public indicator names onto the existing pipeline records."""
    data = {key: inventory[key] for key in ("title", "doi", "abstract")}
    data["entities_extracted"] = [
        dict({k: v for k, v in entity.items() if k != "name"},
             entity_instance=entity["name"], entity_type="Indicator")
        for entity in inventory["entities"]
    ]
    paper_name = data["title"] or data["doi"]
    data["paper_entity"] = (
        {"entity_instance": paper_name, "entity_type": "Paper"} if paper_name else None
    )
    return data


def public_relation(triplet: dict) -> dict:
    result = {name: triplet[field] for field, name in (
        ("source_entity_instance", "source_entity"), ("source_entity_type", "source_entity_type"),
        ("relation", "relation"), ("target_entity_instance", "target_entity"),
        ("target_entity_type", "target_entity_type"),
    )}
    result["evidence"] = triplet.get("evidence", [])
    subtype = RELATION_SUBTYPE_FIELDS[triplet["relation"]]
    if subtype in triplet:
        result[subtype] = triplet[subtype]
    return result


def public_inventory(data: dict) -> dict:
    entities = []
    for row in data["entities_extracted"]:
        entity = {
            field: row[field] for field in IndicatorEntity.model_fields
            if field != "name" and field in row
        }
        entities.append(IndicatorEntity(name=row["entity_instance"], **entity).model_dump())
    return dict(title=data["title"], doi=data["doi"], abstract=data.get("abstract", ""), entities=entities)


def public_extraction(data: dict, relations: list[dict] | None = None) -> dict:
    """Export the entity and relation data without validator or retrieval diagnostics."""
    triplets = data["kg_extraction_triplets"] if relations is None else relations
    return dict(public_inventory(data), relations=[public_relation(t) for t in triplets])


def load_extraction_candidates(payload: dict) -> dict:
    """Read a public candidate snapshot and recreate the pipeline records."""
    saved_inventory = {
        key: value for key, value in payload.items() if key != "relations"
    }
    # Older snapshots can contain indicator properties retired from the current schema.
    if isinstance(saved_inventory.get("entities"), list):
        saved_inventory["entities"] = [
            {key: value for key, value in row.items() if key in IndicatorEntity.model_fields}
            if isinstance(row, dict) else row
            for row in saved_inventory["entities"]
        ]
    inventory = PaperInventory.model_validate(saved_inventory).model_dump()
    rows = []
    for triplet in payload["relations"]:
        if triplet.get("evidence") != []:
            raise ValueError("候选文件须为关系取证前的抽取结果")
        rows.append({key: value for key, value in triplet.items() if key != "evidence"})
    stage = RelationExtraction.model_validate({"relations": rows}).model_dump()
    data = pipeline_inventory(inventory)
    set_pipeline_relations(data, stage["relations"])
    return data


def set_pipeline_relations(data: dict, triplets: list[dict]) -> None:
    aliases = {e["entity_instance"]: e["aliases"] for e in data["entities_extracted"]}
    for triplet in triplets:
        triplet["evidence"] = []
        for side in ("source", "target"):
            if triplet[side + "_entity_type"] == "Indicator":
                name = triplet[side + "_entity_instance"]
                if name not in aliases:
                    raise ValueError("Relation endpoint is outside the supplied inventory")
                triplet[side + "_entity_aliases"] = aliases[name]
            elif not data["paper_entity"] or triplet[side + "_entity_instance"] != data["paper_entity"]["entity_instance"]:
                raise ValueError("Relation Paper endpoint differs from the supplied paper")
    data["kg_extraction_triplets"] = triplets
    data["extraction_protocol"] = dict(
        inventory_passes=INVENTORY_REQUESTS, relation_label_groups=[list(RELATION_LABELS)],
        requests=EXTRACTION_REQUESTS, relation_evidence="deferred",
        endpoint_constraint="inventory", gold_used=False)


def extract_relations(client, model: str, text: str, max_tokens: int, inventory: dict,
                      thinking: str = "enabled") -> dict:
    """Extract fixed relation candidates for both evidence workflows."""
    data = pipeline_inventory(inventory)
    normalize_inventory(data, text)
    context = dict(public_inventory(data), paper_entity=data["paper_entity"])
    stage = request_stage(
        client, model, text, max_tokens, thinking, "关系候选", RelationExtraction,
        "paper_entity 为 null 时省略 Paper 关系。\n\n" + RELATION_EXTRACTION_PROMPT, context,
    )
    partial = dict(entities_extracted=data["entities_extracted"], kg_extraction_triplets=stage["relations"])
    normalize_inventory(partial, text)
    names = {e["entity_instance"] for e in data["entities_extracted"]}
    paper_name = data["title"] or data["doi"]
    unique = {}
    for triplet in partial["kg_extraction_triplets"]:
        for side in ("source", "target"):
            field = side + "_entity_instance"
            raw = triplet[field]
            if triplet[side + "_entity_type"] == "Indicator" and raw not in names:
                matches = [name for name in names if canonical_spelling(name) == canonical_spelling(raw)]
                if len(matches) == 1:
                    triplet[field] = matches[0]
            elif triplet[side + "_entity_type"] == "Paper" and paper_name:
                if canonical_spelling(raw) == canonical_spelling(paper_name):
                    triplet[field] = paper_name
            if triplet[field] != raw:
                triplet.setdefault("entity_name_normalization", {})[field] = raw
        key = (triplet["source_entity_type"], triplet["source_entity_instance"], triplet["relation"],
               triplet["target_entity_type"], triplet["target_entity_instance"])
        unique.setdefault(key, triplet)
    set_pipeline_relations(data, list(unique.values()))
    return data


def extract(client, model: str, text: str, max_tokens: int, thinking: str = "enabled") -> dict:
    """Extract and review the inventory before requesting all relation labels."""
    inventory = extract_inventory(client, model, text, max_tokens, thinking)
    return extract_relations(client, model, text, max_tokens, inventory, thinking)


def verify_evidence(data: dict, markdown: str, threshold: float = 80.0) -> None:
    if not markdown.strip():
        raise ValueError("Markdown is empty; evidence cannot be verified.")
    for triplet in data["kg_extraction_triplets"]:
        triplet["evidence_match"] = match_units(triplet, markdown, threshold)
        triplet["evidence_validated"] = triplet["evidence_match"]["passed"]


def write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def main():
    load_dotenv(SCRIPT_DIR / ".env")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--markdown", required=True, type=Path)
    parser.add_argument("--paper-id", help="Output ID; defaults to the Markdown filename stem")
    parser.add_argument("--date", default=dt.date.today().isoformat())
    parser.add_argument("--model")
    parser.add_argument("--validator-model", help="Semantic validator model; defaults to the extraction model")
    parser.add_argument("--evaluator-model", help="Independent evaluator model; defaults to the extraction model")
    parser.add_argument("--base-url")
    parser.add_argument("--output-root", type=Path, default=SCRIPT_DIR / "output")
    parser.add_argument("--max-tokens", type=int, default=32768)
    parser.add_argument("--thinking", choices=("disabled", "enabled"), default="enabled",
                        help="Reasoning for source-level extraction; enabled improves recall audits")
    parser.add_argument("--relation-evidence", action=argparse.BooleanOptionalAction, default=True,
                        help="Use joint model evidence selection (default); --no-relation-evidence uses Top-k ablation")
    parser.add_argument("--evidence-rounds", type=int, default=1, choices=(0, 1))
    from compact_evidence import add_retrieval_arguments, create_index
    add_retrieval_arguments(parser,legacy_alias=True)
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--extract-only", action="store_true", help="只运行实体抽取、实体核验和关系抽取")
    add_backend_argument(parser)
    args = parser.parse_args()
    try:
        configure_backend(args)
    except ValueError as error:
        parser.error(str(error))
    if args.max_tokens <= 0:
        parser.error("max-tokens must be positive")
    if Path(args.date).name != args.date or args.date in (".", ".."):
        parser.error("date must be a single directory name")
    paper_id = args.paper_id or args.markdown.stem
    if Path(paper_id).name != paper_id or paper_id in (".", "..") or not paper_id:
        parser.error("paper-id must be a nonempty filename without directory components")
    base_url = args.base_url.rstrip("/")
    if base_url.endswith("/chat/completions"):
        parser.error("base-url must be an API base, e.g. https://api.deepseek.com, not /chat/completions")
    paths = [args.output_root / stage / args.date / (paper_id + ".json")
             for stage in ("extracted_papers", "ontology_conformed_papers", "evidence_validated_papers", "validated_papers", "evaluated_papers")]
    if args.extract_only:
        paths = paths[:1]
    final_path = args.output_root / "final_graph" / args.date / (paper_id + ".json")
    outputs = paths if args.extract_only else [*paths, final_path]
    if not args.force and any(path.exists() for path in outputs):
        parser.error("Output already exists; choose a new date or use --force to replace these stage outputs")
    try:
        markdown = args.markdown.expanduser().read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError) as exc:
        parser.error(f"Cannot read Markdown: {exc}")
    if not markdown.strip():
        parser.error("Markdown is empty")
    if not args.extract_only:
        try:
            evidence_index=create_index(markdown,args.evidence_retrieval,args.compact_bge)
        except (OSError,ImportError,ValueError) as exc:
            parser.error(f"Cannot initialize evidence retrieval: {exc}")
    api_key = os.getenv("DEEPSEEK_API_KEY")
    if not api_key:
        parser.error("Set DEEPSEEK_API_KEY in extraction/.env")
    with OpenAI(api_key=api_key, base_url=base_url, timeout=180, max_retries=2) as client:
        data = extract(client, args.model, markdown, args.max_tokens, args.thinking)
    write_json(paths[0], public_extraction(data))
    if args.extract_only:
        print(f"仅抽取完成（{EXTRACTION_REQUESTS} 次请求）：{paths[0]}", flush=True)
        return
    annotate_scientometrics(data)
    write_json(paths[1], data)
    validator_model = args.validator_model or args.model
    print(f"关系证据检索与验证：model={validator_model}", flush=True)
    with OpenAI(api_key=api_key, base_url=base_url, timeout=180, max_retries=2) as client:
        total, valid = collect_data(data, markdown, client, validator_model,
            method="coherent" if args.relation_evidence else "topk", max_rounds=args.evidence_rounds,
            index=evidence_index)
    verify_evidence(data, markdown)
    write_json(paths[2], data)
    write_json(paths[3], data)
    print(f"语义验证通过：{sum(t['valid'] for t in data['kg_extraction_triplets'])} / {total}", flush=True)
    evaluator_model = args.evaluator_model or args.model
    print(f"正在进行独立评估：model={evaluator_model}，逐条重新判断全部关系", flush=True)
    with OpenAI(api_key=api_key, base_url=base_url, timeout=180, max_retries=2) as client:
        eval_total, eval_valid = evaluate_data(data, client, "deepseek", evaluator_model)
    write_json(paths[4], data)
    kept = [t for t in data["kg_extraction_triplets"]
            if all(t[flag] for flag in ("ontology_conformed", "evidence_validated", "valid"))]
    write_json(final_path, public_extraction(data, kept))
    print(f"独立评估通过：{eval_valid} / {eval_total}", flush=True)
    rows = table3(data["kg_extraction_triplets"])
    report_dir = args.output_root / "reports" / args.date / paper_id
    write_report(rows, report_dir, "table3", [paths[4]])
    print(markdown_table(rows), flush=True)
    print(f"C_triplet reports: {report_dir}", flush=True)
    for path in outputs:
        print(path)
    print("Evidence passed:", sum(t["evidence_validated"] for t in data["kg_extraction_triplets"]),
          "/", len(data["kg_extraction_triplets"]))


if __name__ == "__main__":
    main()
