"""共享关系候选，使用独立模型请求摘录旧流程证据。"""
import argparse
import os
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sys
import types
import uuid
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[3]
BASELINE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / 'extraction'))
import prompts_zh as current_prompts
from extract_md_deepseek import (
    EXTRACTION_REQUESTS, INVENTORY_PROMPT, INVENTORY_REVIEW_PROMPT,
    RELATION_EXTRACTION_PROMPT, RELATION_EXTRACTION_PROMPT_PATH,
    load_extraction_candidates, public_extraction, verify_evidence,
)
from extract_md_deepseek import extract as shared_extract
from evaluation_agent import evaluate_data as independent_evaluate_data
from experiments.migrated_baseline.evidence_agent import EVIDENCE_PROMPT, extract_evidence
from llm_backend import add_backend_argument, configure_backend, adapt_request, openai_client as OpenAI
from semantic_prompts import RELATIONS, judge_instruction
from validation_agent import validate_relation_conditions

BASE_COMMIT = 'cb2e962b1ab836f8ba1060c25895124f43dd1b57'
EXTRACTION_PROTOCOL = 'unified_legacy_ontology_then_evidence'
MODULES = ('models', 'scientometrics_ontology', 'evidence_validation_agent',
           'local_formula_evidence', 'validation_agent', 'evaluation_agent',
           'triplet_metrics', 'extract_md_deepseek')


def frozen_source(name):
    """从本目录读取旧代码，校验清单，运行时不依赖Git或当前同名模块。"""
    manifest = json.loads((BASELINE_DIR / 'manifest.json').read_text())
    if manifest['base_commit'] != BASE_COMMIT or name not in MODULES:
        raise ValueError('旧流程代码清单与基准提交不一致')
    source = (BASELINE_DIR / 'frozen' / f'{name}.py').read_bytes()
    if hashlib.sha256(source).hexdigest() != manifest['source_sha256'][name]:
        raise ValueError(f'旧流程冻结源码已改变：{name}，请核对基准版本')
    return source


def prompt_adapter():
    """保留冻结模块对旧抽取模板和属性字符串的要求。"""
    module = types.ModuleType('prompts_zh')
    for name, value in vars(current_prompts).items():
        if not name.startswith('__'):
            setattr(module, name, value)
    module.INDICATOR_DETAILS_PROMPT = (
        current_prompts.INDICATOR_DETAILS_PROMPT + '\nevidence 是一个连续原文字符串。\n'
    )
    module.KG_LINKING_PROMPT = current_prompts.LEGACY_KG_LINKING_PROMPT
    return module


def read_candidates(path, raw, document_sha256):
    """Read a shared candidate snapshot in its original order."""
    data = json.loads(raw)
    config = path.parent / 'config.json'
    if config.is_file():
        source_sha256 = json.loads(config.read_text(encoding='utf-8')).get('document_sha256')
        if source_sha256 and source_sha256 != document_sha256:
            raise ValueError('候选文件对应的论文与给定 Markdown 不一致')
    if 'relations' in data:
        return load_extraction_candidates(data)

    protocol = data.get('extraction_protocol')
    if not isinstance(protocol, dict) or protocol.get('relation_evidence') != 'deferred' or any(
        triplet.get('evidence') or 'paragraph' in triplet or 'evidence_validated' in triplet
        for triplet in data['kg_extraction_triplets']
    ):
        raise ValueError('候选文件须为关系取证前的 01_direct_extraction.json')
    return data


@contextmanager
def legacy_runtime(sources=None):
    """暂时替换本地模块绑定；原源文件逐字编译，结束后恢复当前模块。不得并行使用。"""
    sources = sources or {name: frozen_source(name) for name in MODULES}
    names = ('prompts_zh',) + MODULES
    previous = {name: sys.modules.get(name) for name in names}
    loaded = {}
    try:
        sys.modules['prompts_zh'] = prompt_adapter()
        for name in MODULES:
            module = types.ModuleType(name)
            # 保留旧代码SCRIPT_DIR语义；不从工作区读取这些模块的实现。
            module.__file__ = str(ROOT / 'extraction' / f'{name}.py')
            sys.modules[name] = module
            exec(compile(sources[name], module.__file__, 'exec'), module.__dict__)
            loaded[name] = module
        yield loaded
    finally:
        for name, value in previous.items():
            if value is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = value


def save(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + '.' + uuid.uuid4().hex + '.tmp')
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + '\n')
    tmp.replace(path)


def validate_legacy_data(data, client, _provider, model, *, ungated=False):
    """Collect one shared verdict per eligible candidate, with no retrieval step."""
    called = passed = 0
    for triplet in data['kg_extraction_triplets']:
        ontology_passed = triplet.get('ontology_conformed') is True
        evidence_passed = triplet.get('evidence_validated') is True
        if not ungated and not (ontology_passed and evidence_passed):
            triplet.update(validator_called=False, valid=False, validation_response='not_sent_prior_filters',
                           validator_skip_reason='evidence_match_failed' if ontology_passed else 'ontology_failed')
            continue
        verdict = validate_relation_conditions(client, model, triplet)['verdict']
        triplet.pop('validator_skip_reason', None)
        triplet.update(validator_called=True, valid=verdict == 'valid', validation_response=verdict)
        called += 1
        passed += triplet['valid']
    return called, passed


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--markdown', type=Path)
    parser.add_argument('--output', '--output-root', dest='output', type=Path)
    parser.add_argument('--check-only', action='store_true', help='仅加载和核查原代码，不调用API、不创建实验目录')
    parser.add_argument('--entity-constrained-relations', action='store_true',
                        help='兼容旧命令；当前统一抽取始终约束实体清单端点')
    parser.add_argument('--ungated-validator',action='store_true',
                        help='Run the shared Validator on every extracted record, including prior-stage failures')
    parser.add_argument('--candidates', type=Path, help='复用 01_direct_extraction.json 中的固定候选')
    scope = parser.add_mutually_exclusive_group()
    scope.add_argument('--extract-only', action='store_true', help='保存关系候选后结束')
    scope.add_argument('--evidence-only', action='store_true', help='保存独立取证结果后结束')
    parser.add_argument('--paper-id')
    parser.add_argument('--date', default=datetime.now(ZoneInfo('Asia/Shanghai')).date().isoformat())
    parser.add_argument('--model')
    parser.add_argument('--validator-model')
    parser.add_argument('--evaluator-model')
    parser.add_argument('--base-url')
    parser.add_argument('--threshold', type=float, default=80.0)
    parser.add_argument('--max-tokens', type=int, default=16384)
    parser.add_argument('--thinking', choices=('disabled','enabled'), default='disabled')
    # 接受历史命令中的开关。短证据模式始终关闭跨块公式补全。
    parser.add_argument('--no-local-formula-completion', action='store_true',
                        default=True, help=argparse.SUPPRESS)
    from dotenv import load_dotenv
    load_dotenv(ROOT / "extraction/.env")
    add_backend_argument(parser)
    args = parser.parse_args()
    sources = {name: frozen_source(name) for name in MODULES}
    hashes = {name: hashlib.sha256(source).hexdigest() for name, source in sources.items()}
    with legacy_runtime(sources) as modules:
        ontology = modules['scientometrics_ontology'].annotate_scientometrics
        metrics = modules['triplet_metrics']
        mode = EXTRACTION_PROTOCOL
        if not args.ungated_validator:
            mode += '_filtered_validator'
        if args.check_only:
            print(json.dumps(dict(base_commit=BASE_COMMIT, mode=mode,
                entity_constrained_relations=True,extraction_requests=EXTRACTION_REQUESTS,
                frozen_modules=list(MODULES), source_sha256=hashes, api_calls=0,
                relation_evidence_schema='evidence 原文字符串数组',
                evidence_requests='本体检查通过后，每条候选一次独立请求',
                detail_evidence_schema='局限性逐字原文数组 evidence_sentences',
                local_formula_completion=False,
                candidate_review=False, evidence_retrieval=False,
                condition_role_selection=False, exclusivity='旧提交本体阶段检查，不使用验证后门控',
                validator_input='all_extracted' if args.ungated_validator else 'ontology_conformed AND evidence_validated',
                validator_implementation='shared_relation_conditions', validator_max_expansions=0,
                judge_evidence='Validator 和 Evaluator 接收关系的原文片段数组'), ensure_ascii=False, indent=2))
            return
        backend = configure_backend(args)
        if not args.markdown or not args.output:
            parser.error('必须指定--markdown和新的--output目录')
        out = args.output.resolve()
        if out.exists():
            parser.error('目录已存在，不能覆盖历史实验；请指定新目录')
        markdown = args.markdown.expanduser().read_text(encoding='utf-8-sig')
        if not markdown.strip(): parser.error('原文为空')
        document_sha256 = hashlib.sha256(markdown.encode()).hexdigest()
        fixed_candidates = None
        candidate_sha256 = None
        if args.candidates:
            try:
                path = args.candidates.expanduser().resolve()
                raw = path.read_bytes()
                fixed_candidates = read_candidates(path, raw, document_sha256)
                candidate_sha256 = hashlib.sha256(raw).hexdigest()
            except (OSError, ValueError, TypeError, KeyError) as error:
                parser.error(f'无法读取固定候选：{error}')
        extraction_requests = EXTRACTION_REQUESTS if fixed_candidates is None else 0
        if not 0 <= args.threshold <= 100 or args.max_tokens <= 0:
            parser.error('阈值须为0至100，max-tokens须为正数')
        paper_id = args.paper_id or args.markdown.stem
        for label,value in [('date',args.date),('paper-id',paper_id)]:
            if not value or Path(value).name != value or value in ('.','..'):
                parser.error(f'{label}必须是单个非空目录或文件名')
        adapter = sys.modules['prompts_zh']
        prompt_names = ('SYSTEM_INSTRUCTION','METADATA_EXTRACTION','INDICATOR_DETAILS_PROMPT',
                        'ENTITY_EXTRACTION_PROMPT','KG_LINKING_PROMPT','EVALUATION_PROMPT')
        prompts = {name:getattr(adapter,name) for name in prompt_names}
        prompts.update(INVENTORY_PROMPT=INVENTORY_PROMPT, INVENTORY_REVIEW_PROMPT=INVENTORY_REVIEW_PROMPT,
                       RELATION_EXTRACTION_PROMPT=RELATION_EXTRACTION_PROMPT, EVIDENCE_PROMPT=EVIDENCE_PROMPT)
        prompts.update({f'VALIDATOR_{relation}': judge_instruction(relation, 'validator') for relation in RELATIONS})
        save(out/'config.json',dict(service=backend.public_config(),mode=mode,base_commit=BASE_COMMIT,
            validator_implementation='shared_relation_conditions', validator_max_expansions=0,
            evaluator_implementation='shared_current_independent_evidence_judge',
            evaluator_source_sha256={name:hashlib.sha256((ROOT/'extraction'/name).read_bytes()).hexdigest()
                for name in ('evaluation_agent.py','evaluation_rubric.py')},
            entity_constrained_relations=True,extraction_requests=extraction_requests,
            candidates_sha256=candidate_sha256,evidence_requests_per_conformant_candidate=0 if args.extract_only else 1,
            validator_input='all_extracted' if args.ungated_validator else 'ontology_conformed AND evidence_validated',
            document_path=str(args.markdown.resolve()),document_sha256=document_sha256,
            base_source_sha256=hashes,prompt_sha256={k:hashlib.sha256(v.encode()).hexdigest() for k,v in prompts.items()},
            options={k:v for k,v in vars(args).items() if k not in ('markdown','output','base_url','candidates')},
            relation_evidence_schema='evidence 原文字符串数组',post_validation_exclusivity=False,
            unified_extractor_sha256=hashlib.sha256((ROOT/'extraction/extract_md_deepseek.py').read_bytes()).hexdigest(),
            extraction_only=args.extract_only,evidence_only=args.evidence_only,
            comparison_note='先固定三元组并进行本体检查，再对通过的候选逐条摘录原文。引文逐片匹配全文后交给 Validator。'))
        save(out/'injected_prompts.json',prompts)
        save(out/'relation_stage_adapter.json',dict(endpoint_constraint='inventory',
            context_added=['entities'],
            extraction_requests=extraction_requests,shared_joint_inventory=True,
            relation_evidence=dict(field='evidence',items='verbatim strings',source='separate_llm_request',
                                   prerequisite='ontology_conformed'),
            actual_extraction_requests='api_calls/'))
        for name, source in sources.items():
            dest=out/'base_commit_code'/f'{name}.py';dest.parent.mkdir(parents=True,exist_ok=True);dest.write_bytes(source)
        for name, source in [('run.py',Path(__file__).read_bytes()),('prompts_zh.py',(ROOT/'extraction/prompts_zh.py').read_bytes()),
                             (RELATION_EXTRACTION_PROMPT_PATH.name, RELATION_EXTRACTION_PROMPT_PATH.read_bytes()),
                             ('evidence_agent.py',(BASELINE_DIR/'evidence_agent.py').read_bytes()),
                             ('evaluation_agent.py',(ROOT/'extraction/evaluation_agent.py').read_bytes()),
                             ('evaluation_rubric.py',(ROOT/'extraction/evaluation_rubric.py').read_bytes()),
                             ('validation_agent.py',(ROOT/'extraction/validation_agent.py').read_bytes()),
                             ('semantic_prompts.py',(ROOT/'extraction/semantic_prompts.py').read_bytes()),
                             ('semantic_judgment.py',(ROOT/'extraction/semantic_judgment.py').read_bytes()),
                             ('evidence_schema.py',(ROOT/'extraction/evidence_schema.py').read_bytes()),
                             ('extract_md_deepseek.py',(ROOT/'extraction/extract_md_deepseek.py').read_bytes()),
                             ('entity_names.py',(ROOT/'extraction/entity_names.py').read_bytes()),
                             ('extraction_policy.py',(ROOT/'extraction/extraction_policy.py').read_bytes())]:
            dest=out/'launcher_code'/name;dest.parent.mkdir(parents=True,exist_ok=True);dest.write_bytes(source)
        # 仅审计实际请求；不缓存或改写请求、响应、重试参数。
        save(out/'launcher_backend.json',backend.public_config())
        (out/'launcher_code/llm_backend.py').write_bytes((ROOT/'extraction/llm_backend.py').read_bytes())
        def recording_client(*a, **kw):
            client=OpenAI(*a,**kw)
            create=client.chat.completions.create
            def recorded(**request):
                request = adapt_request(request)
                response=create(**request)
                save(out/'api_calls'/f'{uuid.uuid4().hex}.json',dict(request=request,response=response.model_dump()))
                return response
            client.chat.completions.create=recorded
            return client

        def client_for_stage():
            return recording_client(api_key=os.environ['DEEPSEEK_API_KEY'],
                                    base_url=args.base_url, timeout=180, max_retries=2)

        def save_stage(stage, data):
            path = out / stage / args.date / f'{paper_id}.json'
            save(path, data)
            return path

        try:
            if fixed_candidates is None:
                with client_for_stage() as client:
                    data = shared_extract(client, backend.model, markdown, args.max_tokens, args.thinking)
            else:
                data = fixed_candidates
            candidate_output = public_extraction(data)
            # Historical fixed candidates keep their original checkpoint schema.
            save(out / '01_direct_extraction.json', candidate_output if 'abstract' in data else data)
            triplets = data['kg_extraction_triplets']
            evidence_requests = 0
            if not args.extract_only:
                if not args.evidence_only:
                    save_stage('extracted_papers', candidate_output)
                ontology(data)
                save_stage('ontology_conformed_papers', data)
                eligible = [t for t in triplets if t['ontology_conformed']]
                if eligible:
                    with client_for_stage() as client:
                        for triplet in eligible:
                            triplet['evidence'] = extract_evidence(
                                client, backend.model, markdown, triplet, args.max_tokens, args.thinking)
                evidence_requests = len(eligible)
                data['extraction_protocol'].update(
                    relation_evidence='separate_llm_quotes', relation_evidence_requests=evidence_requests)
                # Ontology may orient alternative_to canonically. Match quotes back to
                # the original candidates so paired comparisons keep their input keys.
                evidence_rows = [
                    dict(candidate, evidence=triplet.get('evidence', []))
                    for candidate, triplet in zip(candidate_output['relations'], triplets, strict=True)
                ]
                save(out / '02_relation_evidence.json', dict(candidate_output, relations=evidence_rows))

            summary = dict(complete=True, mode=mode, indicator_entities=len(data['entities_extracted']),
                           extraction_requests=extraction_requests, relation_evidence_requests=evidence_requests,
                           candidates=len(triplets))
            status = dict(complete=True)
            if args.extract_only or args.evidence_only:
                scope = 'extraction_only' if args.extract_only else 'evidence_only'
                summary['scope'] = status['scope'] = scope
            else:
                verify_evidence(data, markdown, args.threshold)
                save_stage('evidence_validated_papers', data)
                with client_for_stage() as client:
                    called, passed = validate_legacy_data(
                        data, client, 'deepseek', args.validator_model or backend.model,
                        ungated=args.ungated_validator)
                save_stage('validated_papers', data)
                with client_for_stage() as client:
                    independent_evaluate_data(data, client, 'deepseek', args.evaluator_model or backend.model)
                result = save_stage('evaluated_papers', data)
                report_dir = out / 'reports' / args.date / paper_id
                metrics.write_report(metrics.table3(triplets), report_dir, 'table3', [result])
                kept = [t for t in triplets if all(t[f] for f in ('ontology_conformed', 'evidence_validated', 'valid'))]
                save(out / 'final_graph.json', public_extraction(data, kept))
                evaluated_positive = sum(t['eval'] for t in kept)
                summary.update(kept=len(kept), evaluator_positive_kept=evaluated_positive,
                               validator_input_count=called, validator_pass_count=passed,
                               validator_reject_count=called - passed, validator_skipped_count=len(triplets) - called,
                               c_triplet=evaluated_positive / len(kept) if kept else None,
                               evaluated_file=str(result), table3_file=str(report_dir / 'table3.md'))
            summary['finished_utc'] = datetime.now(timezone.utc).isoformat()
            save(out / 'summary.json', summary)
            save(out / 'status.json', status)
            print(json.dumps(summary, ensure_ascii=False, indent=2))
        except BaseException as error:
            save(out / 'status.json', dict(complete=False, error_type=type(error).__name__, message=str(error)))
            raise


if __name__=='__main__': main()
