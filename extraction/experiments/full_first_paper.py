"""Fresh first-paper pipeline, with new-run-only API caching and stage checkpoints.

Never loads historical entities, candidates or verdicts. On interruption, resume the
same code/output directory; no failure is counted as a semantic rejection.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
import copy
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sys
import time
import uuid

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'extraction'))
from llm_backend import add_backend_argument, configure_backend, adapt_request, openai_client as OpenAI
from dotenv import load_dotenv
from openai.types.chat import ChatCompletion
from extract_md_deepseek import (
    EXTRACTION_REQUESTS, RELATION_EXTRACTION_PROMPT, RELATION_EXTRACTION_PROMPT_PATH,
    extract, load_extraction_candidates, public_extraction, verify_evidence,
)
from evidence_index import EvidenceIndex
from evidence_schema import EVIDENCE_MATCH_CONFIG
from evidence_selection import DEFAULT_EVIDENCE_MAX_CHARS
from scientometrics_ontology import annotate_scientometrics
from relation_evidence import collect_indexed_evidence
from evaluation_agent import evaluate_triplet_assessment
from validation_agent import parse_label
from prompts_zh import multi_evidence_evaluation_prompt
from semantic_prompts import RELATIONS, judge_instruction
from triplet_metrics import table3, write_report


def save(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + '.' + uuid.uuid4().hex + '.tmp')
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + '\n')
    tmp.replace(path)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--markdown', type=Path, required=True)
    p.add_argument('--output', type=Path, required=True)
    p.add_argument('--workers', type=int, default=2)
    p.add_argument('--extraction-thinking',choices=('enabled','disabled'),default='enabled')
    p.add_argument('--extraction-max-tokens',type=int,default=32768)
    p.add_argument('--extract-only', action='store_true',
                   help='只运行实体抽取、实体核验和关系抽取')
    from compact_evidence import add_retrieval_arguments, create_index, retrieval_metadata
    add_retrieval_arguments(p)
    p.add_argument('--repair-attempts', type=int, default=0,
                   help='Fresh attempts for malformed model responses')
    load_dotenv(ROOT / 'extraction/.env')
    add_backend_argument(p)
    p.add_argument('--model')
    p.add_argument('--base-url')
    args = p.parse_args()
    backend = configure_backend(args)
    if args.workers < 1 or args.repair_attempts < 0 or args.extraction_max_tokens < 1:
        p.error('Invalid worker or repair count')
    out = args.output
    out.mkdir(parents=True, exist_ok=True)
    text = args.markdown.read_text(encoding='utf-8-sig')
    try:
        index = None if args.extract_only else create_index(text,args.evidence_retrieval,args.compact_bge)
    except (OSError,ImportError,ValueError) as exc:
        p.error(f'Cannot initialize evidence retrieval: {exc}')
    load_dotenv(ROOT / 'extraction/.env')
    model = backend.model
    config = dict(document_path=str(args.markdown.resolve()), document_sha256=index.sha256 if index else hashlib.sha256(text.encode()).hexdigest(),
        characters=len(text), service=backend.public_config(), model=model, workers=args.workers, fresh_entity_extraction=True,
        extraction_stages=['paper_indicator_inventory', 'indicator_inventory_review', 'all_relations'],
        extraction_requests=EXTRACTION_REQUESTS, extraction_only=args.extract_only,
        relation_extraction_prompt_sha256=hashlib.sha256(RELATION_EXTRACTION_PROMPT.encode()).hexdigest(),
        fulltext_evidence_recovery=False,
        extraction_thinking=args.extraction_thinking, extraction_max_tokens=args.extraction_max_tokens,
        evidence_matching=dict(EVIDENCE_MATCH_CONFIG),
        historical_candidates_used=False, external_cache_used=False,
        selector='coherent', validator_feedback=not args.extract_only, targeted_expansion=not args.extract_only,
        pool_size=12, max_expansions=1, limit=8 if args.evidence_retrieval=='compact' else 6,
        core_limit=6, context_margin=2 if args.evidence_retrieval=='compact' else 0,
        max_chars=None if args.evidence_retrieval=='compact' else DEFAULT_EVIDENCE_MAX_CHARS,
        validator_prompt_sha256={relation: hashlib.sha256(judge_instruction(relation, 'validator').encode()).hexdigest()
                                 for relation in RELATIONS},
        evaluator_sha256=hashlib.sha256(multi_evidence_evaluation_prompt().encode()).hexdigest())
    if not args.extract_only and args.evidence_retrieval=='compact':
        from dataclasses import asdict
        from evidence_retrieval import FrozenBGE, retrieval_query
        from compact_evidence import BEST_FIRST_POOL_CONFIG, BEST_FIRST_POOL_PACK
        config['compact_retrieval'] = dict(config=asdict(BEST_FIRST_POOL_CONFIG), pack=BEST_FIRST_POOL_PACK,
                                           revision=FrozenBGE.revision, model=FrozenBGE.model,
                                           validator='conditions')
        config['repair_attempts'] = args.repair_attempts
    config['evidence_retrieval'] = retrieval_metadata(index) if index else None
    path = out / 'config.json'
    if path.exists() and json.loads(path.read_text()) != config:
        raise ValueError('Config/source changed: choose a new output directory')
    save(path, config)
    names = ['llm_backend.py','extract_md_deepseek.py', 'evidence_index.py', 'evidence_selection.py',
                 'evidence_schema.py', 'relation_evidence.py', 'scientometrics_ontology.py',
                 'prompts_zh.py', 'validation_agent.py', 'evaluation_agent.py', 'evaluation_rubric.py', 'triplet_metrics.py',
                 'experiments/full_first_paper.py', RELATION_EXTRACTION_PROMPT_PATH.name]
    names += ['evidence_chunking.py','evidence_retrieval.py','compact_evidence.py',
              'rcec_rule_queries.py','rcec_score_fusion.py']
    names += ['entity_names.py','extraction_policy.py','semantic_prompts.py','semantic_judgment.py','judgment_policy.py']
    for name in names:
        raw = (ROOT / 'extraction' / name).read_bytes()
        dest = out / 'code' / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.exists() and dest.read_bytes() != raw:
            raise ValueError('Code changed: choose a new output directory')
        dest.write_bytes(raw)

    def perform(operation):
        cl = OpenAI(api_key=os.environ['DEEPSEEK_API_KEY'], base_url=os.getenv('DEEPSEEK_BASE_URL'),
                    timeout=180, max_retries=2 if args.evidence_retrieval=='compact' else 0)
        create = cl.chat.completions.create
        last = None
        def cached(**kw):
            kw = adapt_request(kw)
            nonlocal last
            h = hashlib.sha256(json.dumps(kw, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
            dest = out / 'api_calls' / f'{h}.json'
            last = dest
            if dest.exists():
                return ChatCompletion.model_validate(json.loads(dest.read_text())['response'])
            r = create(**kw)
            save(dest, dict(request=kw, response=r.model_dump()))
            return r
        cl.chat.completions.create = cached
        with cl:
            for attempt in range(args.repair_attempts+1):
                last = None
                try:
                    return operation(cl)
                except (ValueError, KeyError) as exc:
                    if attempt==args.repair_attempts or last is None or not last.exists():
                        raise
                    audit = out/'malformed_responses'/f'{last.stem}-{uuid.uuid4().hex}.json'
                    audit.parent.mkdir(parents=True,exist_ok=True)
                    last.replace(audit)
                    save(audit.with_suffix('.error.json'),dict(error=str(exc),cached_request=last.name))
    started = time.monotonic()
    stage = 'extraction'
    try:
        dest = out / '01_direct_extraction.json'
        if dest.exists():
            data = load_extraction_candidates(json.loads(dest.read_text()))
        else:
            data = perform(lambda cl:extract(cl, model, text, args.extraction_max_tokens,args.extraction_thinking))
            save(dest, public_extraction(data))
        print('Fresh entities:', len(data['entities_extracted']), 'direct candidates:',
              len(data['kg_extraction_triplets']), flush=True)
        if args.extract_only:
            summary = dict(complete=True, scope='extraction_only', extraction_requests=EXTRACTION_REQUESTS,
                indicator_entities=len(data['entities_extracted']),
                direct_candidates=len(data['kg_extraction_triplets']),
                elapsed_seconds_this_invocation=round(time.monotonic()-started, 2),
                finished_utc=datetime.now(timezone.utc).isoformat())
            save(out / 'summary.json', summary)
            save(out / 'status.json', dict(complete=True, scope='extraction_only'))
            print(json.dumps(summary, ensure_ascii=False), flush=True)
            return
        stage = 'ontology'
        annotate_scientometrics(data)
        save(out / '03_ontology.json', data)
        stage = 'evidence_and_validation'
        if args.evidence_retrieval=='compact':
            for i,t in enumerate(data['kg_extraction_triplets']):
                if not t['ontology_conformed'] or (out/'validation_checkpoints'/f'{i:04d}.json').exists():
                    continue
                oriented = index.orient_alternative(t) if t['relation']=='alternative_to' else t
                index.rank(oriented,retrieval_query(oriented))

        def validate(item):
            i, original = item
            dest = out / 'validation_checkpoints' / f'{i:04d}.json'
            if dest.exists():
                return json.loads(dest.read_text())
            t = copy.deepcopy(original)
            if t['ontology_conformed']:
                def collect(cl):
                    candidate = copy.deepcopy(original)
                    collect_indexed_evidence(candidate,index,cl,model)
                    return candidate
                t = perform(collect)
            else:
                t.update(evidence=[], evidence_validated=False, valid=False,
                         evidence_status='not_in_ontology', validation_response='not_in_ontology')
            save(dest, t)
            print(f"Validator {i}: {t['source_entity_instance']} {t['relation']} {t['target_entity_instance']} = {t['valid']}", flush=True)
            return t
        with ThreadPoolExecutor(max_workers=args.workers) as pool:
            data['kg_extraction_triplets'] = list(pool.map(validate, enumerate(data['kg_extraction_triplets'])))
        verify_evidence(data, text)
        save(out / '04_validated.json', data)
        stage = 'evaluation'
        def evaluate(item):
            i, original = item
            dest = out / 'evaluation_checkpoints' / f'{i:04d}.json'
            if dest.exists():
                return json.loads(dest.read_text())
            t = copy.deepcopy(original)
            def evaluate_once(cl):
                return evaluate_triplet_assessment(cl,'deepseek',model,t)
            t['evaluation_details']=perform(evaluate_once)
            t['evaluation_response']=t['evaluation_details']['verdict']
            t['eval']=parse_label(t['evaluation_response'])
            save(dest, t)
            print(f'Evaluator {i}: {t["eval"]}', flush=True)
            return t
        with ThreadPoolExecutor(max_workers=args.workers) as pool:
            data['kg_extraction_triplets'] = list(pool.map(evaluate, enumerate(data['kg_extraction_triplets'])))
        save(out / '05_evaluated.json', data)
        rows = table3(data['kg_extraction_triplets'])
        write_report(rows, out, 'table3', [out / '05_evaluated.json'])
        kept = [t for t in data['kg_extraction_triplets'] if all(t[f] for f in ('ontology_conformed', 'evidence_validated', 'valid'))]
        save(out / 'final_graph.json', public_extraction(data, kept))
        summary = dict(complete=True, indicator_entities=len(data['entities_extracted']),
            direct_candidates=len(data['kg_extraction_triplets']),
            kept=len(kept), evaluator_positive_kept=sum(t['eval'] for t in kept),
            c_triplet=sum(t['eval'] for t in kept)/len(kept) if kept else None,
            elapsed_seconds_this_invocation=round(time.monotonic()-started, 2),
            finished_utc=datetime.now(timezone.utc).isoformat())
        save(out / 'summary.json', summary)
        save(out / 'status.json', dict(complete=True))
        print(json.dumps(summary, ensure_ascii=False), flush=True)
    except Exception as exc:
        save(out / 'status.json', dict(complete=False, stage=stage, error_type=type(exc).__name__, message=str(exc)))
        raise


if __name__ == '__main__':
    main()
