"""Direct quotation of evidence for a fixed relation candidate."""

import json
from typing import Annotated

from pydantic import BaseModel, ConfigDict, StringConstraints

from extract_md_deepseek import public_relation


EVIDENCE_PROMPT = """给定论文全文和一个固定的候选三元组，请摘录能够共同支持该关系的原文。
只返回 JSON 对象 {"evidence": [...]}。每个元素逐字引用一处连续原文，
不同位置的引文分别保存。找不到支持该关系的原文时，返回 {"evidence": []}。"""


class RelationEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid")
    evidence: list[Annotated[str, StringConstraints(pattern=r"\S")]]


def extract_evidence(client, model, markdown, triplet, max_tokens, thinking):
    candidate = public_relation(triplet)
    del candidate['evidence']
    response = client.chat.completions.create(
        model=model,
        temperature=0,
        response_format={"type": "json_object"},
        max_tokens=max_tokens,
        extra_body={"thinking": {"type": thinking}},
        messages=[
            {"role": "system", "content": EVIDENCE_PROMPT},
            {"role": "user", "content": "候选三元组：\n" + json.dumps(candidate, ensure_ascii=False)
             + "\n\n论文全文：\n" + markdown},
        ],
    )
    choice = response.choices[0]
    if choice.finish_reason != "stop":
        raise ValueError(
            f"Evidence extraction for {candidate!r} did not finish: {choice.finish_reason}"
        )
    return RelationEvidence.model_validate_json(choice.message.content or "").evidence
