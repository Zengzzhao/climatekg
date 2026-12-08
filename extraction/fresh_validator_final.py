"""Freshly assemble chains from six saved methods and publish Validator-only finals."""
import argparse
from pathlib import Path
import time
from uuid import uuid4
import json
from openai import APIError

from compare_evidence_methods import (
    ASSEMBLY_PROMPT, FULLTEXT_PROMPT, METHODS, candidate_record, digest,
    evidence_pool, locate, publication_payload, read_json, request_chains,
)
from experiments.migrated_baseline.run import save
from extract_md_deepseek import load_extraction_candidates, public_relation
from llm_backend import add_backend_argument, configure_backend, openai_client
from semantic_prompts import RELATIONS, VALIDATOR_RELATIONS
from validation_agent import validate_relation_conditions


def method_evidence(directory, markdown, payload):
    rows = {}
    for method in METHODS:
        data = read_json(directory / f'{method}.json')
        saved_candidates = [{key: value for key, value in row.items() if key != 'evidence'}
                            for row in data.get('relations', [])]
        source_candidates = [{key: value for key, value in row.items() if key != 'evidence'}
                             for row in payload.get('relations', [])]
        if saved_candidates != source_candidates:
            raise ValueError(f'{method}.json candidates do not match source JSON')
        texts = []
        for relation in data['relations']:
            if not isinstance(relation.get('evidence'), list) or any(not isinstance(x, str) for x in relation['evidence']):
                raise ValueError(f'{method}.json has malformed evidence')
            texts.append([span for text in relation['evidence'] if (span := locate(text, markdown))])
        rows[method] = texts
    return [{method: rows[method][i] for method in METHODS} for i in range(len(payload['relations']))]


def fresh_request(client, model, candidate, instructions, payload):
    rules = VALIDATOR_RELATIONS.get(candidate['relation'], RELATIONS[candidate['relation']])
    last_error = None
    for attempt in range(3):
        request = dict(
            model=model, temperature=0, max_tokens=3500, response_format={'type': 'json_object'},
            extra_body={'thinking': {'type': 'disabled'}},
            messages=[
                {'role': 'system', 'content': rules + '\n' + instructions},
                {'role': 'user', 'content': json.dumps(dict(candidate=candidate, **payload), ensure_ascii=False)},
            ],
        )
        for api_attempt in range(4):
            try:
                response = client.chat.completions.create(**request)
                break
            except APIError:
                if api_attempt == 3:
                    raise
                time.sleep(5 * (2 ** api_attempt))
        try:
            choice = response.choices[0]
            if choice.finish_reason != 'stop':
                raise ValueError(f'Incomplete fresh chain proposal: {choice.finish_reason}')
            value = json.loads(choice.message.content or '')
            return response, value
        except (ValueError, KeyError, IndexError) as error:
            last_error = error
            if attempt < 2:
                time.sleep(attempt + 1)
    raise last_error


def judge_fresh(client, model, triple, spans, directory, index, counter):
    evidence = [span['text'] for span in spans]
    last_error = None
    for attempt in range(4):
        try:
            result = validate_relation_conditions(client, model, dict(triple, evidence=evidence))
            break
        except (ValueError, KeyError, IndexError, TypeError) as error:
            last_error = error
            if attempt == 3:
                raise
            time.sleep(attempt + 1)
    if last_error and not result:
        raise last_error
    counter[0] += 1
    save(directory / 'validator' / f'{index:03}-{counter[0]:04}.json',
         dict(evidence=spans, result=result))
    return result


def relation_chains(client, model, triple, method_outputs, markdown, audit_dir, index):
    pool = evidence_pool(method_outputs)
    candidate = public_relation(triple)
    candidate.pop('evidence', None)
    accepted, attempts = [], []
    seen = set()
    counter = [0]

    def check(texts, origin):
        spans = [locate(text, markdown) for text in texts]
        if not spans or any(span is None for span in spans):
            return
        spans_by_text = {' '.join(span['text'].split()): span for span in spans}
        key = frozenset(spans_by_text)
        if not key or key in seen:
            return
        seen.add(key)
        fragments = sorted(spans_by_text.values(), key=lambda span: (span['start'], span['end']))
        verdict = judge_fresh(client, model, triple, fragments, audit_dir, index, counter)
        attempt = dict(origin=origin, fragments=fragments, evidence=[s['text'] for s in fragments],
                       verdict=verdict['verdict'], reason=verdict['reason'],
                       response_id=verdict['response_id'])
        attempts.append(attempt)
        if verdict['verdict'] == 'valid':
            accepted.append(attempt)

    if pool:
        response, proposals = fresh_request(
            client, model, candidate, ASSEMBLY_PROMPT,
            dict(excerpts=[{key: unit[key] for key in ('id', 'text', 'start', 'end')}
                           for unit in pool.values()]))
        save(audit_dir / 'assembly' / f'{index:03}-pool-{uuid4().hex}.json',
             dict(candidate=candidate, response=response.model_dump(), proposals=proposals))
        chains = proposals.get('chains')
        if (not isinstance(chains, list)
                or any(not isinstance(chain, list) or not chain
                       or any(not isinstance(uid, str) or uid not in pool for uid in chain)
                       for chain in chains)):
            raise ValueError(f'Malformed pool chains for relation {index}')
        for chain in chains:
            check([pool[uid]['text'] for uid in chain], 'six_methods')

    round_index = 0
    while not accepted:
        round_index += 1
        feedback = [dict(evidence=row['evidence'], verdict=row['verdict'], reason=row['reason'])
                    for row in attempts]
        response, proposals = fresh_request(
            client, model, candidate, FULLTEXT_PROMPT,
            dict(round=round_index, previous_attempts=feedback, markdown=markdown))
        save(audit_dir / 'assembly' / f'{index:03}-fulltext-{round_index:02}-{uuid4().hex}.json',
             dict(candidate=candidate, response=response.model_dump(), proposals=proposals))
        chains = proposals.get('chains')
        if (not isinstance(chains, list)
                or any(not isinstance(chain, list) or not chain
                       or any(not isinstance(text, str) for text in chain) for chain in chains)):
            raise ValueError(f'Malformed full-text chains for relation {index}')
        start_count = len(attempts)
        for chain in chains:
            check(chain, 'fulltext')
        if len(attempts) == start_count:
            break
    return accepted


def main():
    desktop = Path.home() / 'Desktop'
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--input-root', type=Path, default=desktop / '数据/2024')
    parser.add_argument('--markdown-root', type=Path, default=desktop / '毕设论文/数据集md/2024')
    parser.add_argument('--output-root', type=Path, default=desktop / 'extract/2024')
    parser.add_argument('--audit-root', type=Path, default=Path(__file__).resolve().parent.parent / 'outputs/fresh_validator_final')
    parser.add_argument('--limit', type=int, default=10)
    parser.add_argument('--offset', type=int, default=0,
                        help='skip this many sorted source files before --limit')
    parser.add_argument('--after',
                        help='start after this exact source JSON filename in sorted input order')
    parser.add_argument('--skip-existing-final', action='store_true',
                        help='skip papers whose destination already contains final.json')
    parser.add_argument('--retry-invalid-final', action='store_true',
                        help='with --skip-existing-final, retry papers whose final has invalid relations')
    parser.add_argument('--empty-only', action='store_true',
                        help='process only source papers with no relations (no model calls)')
    parser.add_argument('--model')
    parser.add_argument('--base-url')
    add_backend_argument(parser)
    args = parser.parse_args()
    if args.limit < 1 or args.offset < 0:
        parser.error('--limit must be positive and --offset nonnegative')
    backend = configure_backend(args)
    all_paths = sorted(p for p in args.input_root.resolve().glob('*.json') if p.is_file())
    if args.after:
        marker = next((i for i, path in enumerate(all_paths) if path.name == args.after), None)
        if marker is None:
            parser.error(f'--after filename not found in input directory: {args.after}')
        all_paths = all_paths[marker + 1:]
    if args.empty_only:
        all_paths = [path for path in all_paths if not read_json(path).get('relations', [])]
    all_paths = all_paths[args.offset:]
    if args.skip_existing_final:
        def should_process(path):
            final_path = args.output_root.resolve() / path.name / 'final.json'
            if not final_path.is_file():
                return True
            if not args.retry_invalid_final:
                return False
            final_payload = read_json(final_path)
            return any(not relation.get('valid', False)
                       for relation in final_payload.get('relations', []))
        all_paths = [path for path in all_paths if should_process(path)]
    paths = all_paths[:args.limit]
    embedder = None

    for path in paths:
        payload = read_json(path)
        destination = args.output_root.resolve() / path.name
        markdown_path = args.markdown_root.resolve() / path.stem / 'full.md'
        markdown = markdown_path.read_bytes().decode('utf-8')
        relation_rows = payload.get('relations')
        if not isinstance(relation_rows, list):
            raise ValueError(f'{path.name}: relations must be an array')
        run_id = uuid4().hex
        paper_id = 'paper-' + uuid4().hex[:20]
        audit_dir = args.audit_root.resolve() / paper_id / run_id
        save(audit_dir / 'input.json', dict(source=str(path.resolve()), source_sha256=digest(path),
             markdown=str(markdown_path), markdown_sha256=digest(markdown_path), model=backend.model,
             protocol='fresh_validator_only', run_id=run_id))

        if not relation_rows:
            save(destination / 'final.json', dict(payload, relations=[]))
            save(audit_dir / 'summary.json', dict(candidate_count=0, confirmed=0, failed=0, valid_chains=0))
            print(f'{path.name} | 0/0 关系 | 已生成 final.json', flush=True)
            continue

        rows = method_evidence(destination, markdown, payload)
        triples = load_extraction_candidates(payload)['kg_extraction_triplets']
        if len(triples) != len(relation_rows):
            raise ValueError(f'{path.name}: candidate count differs after validation')
        existing_final_path = destination / 'final.json'
        existing_final = (read_json(existing_final_path)
                          if args.skip_existing_final and args.retry_invalid_final
                          and existing_final_path.is_file() else None)
        existing_relations = (existing_final.get('relations', [])
                              if isinstance(existing_final, dict) else [])
        accepted_by_relation = []
        with openai_client(api_key=backend.api_key, base_url=backend.base_url,
                           timeout=90, max_retries=0) as client:
            api_failure = None
            for index, (triple, evidence) in enumerate(zip(triples, rows, strict=True), 1):
                if (index <= len(existing_relations)
                        and existing_relations[index - 1].get('valid', False)
                        and existing_relations[index - 1].get('evidence')):
                    accepted_by_relation.append(existing_relations[index - 1]['evidence'])
                    print(f'{path.name} | 关系 {index}/{len(triples)} | 保留已有通过链', flush=True)
                    continue
                try:
                    accepted = relation_chains(client, backend.model, triple, evidence, markdown, audit_dir, index)
                except APIError as error:
                    api_failure = dict(relation=index, error=repr(error))
                    save(audit_dir / 'api_failure.json', api_failure)
                    print(f'{path.name} | 关系 {index}/{len(triples)} | API 错误，未写 final.json，稍后续跑', flush=True)
                    break
                accepted_by_relation.append(accepted)
                print(f'{path.name} | 关系 {index}/{len(triples)} | {len(accepted)} 条通过', flush=True)
        if api_failure:
            continue

        final_rows = []
        for original, accepted in zip(relation_rows, accepted_by_relation, strict=True):
            if accepted and isinstance(accepted[0], list):
                evidence_chains = accepted
            else:
                evidence_chains = [row['evidence'] for row in accepted]
            final_rows.append(dict(original, evidence=evidence_chains,
                                   valid=bool(evidence_chains)))
        save(destination / 'final.json', dict(payload, relations=final_rows))
        save(audit_dir / 'summary.json', dict(candidate_count=len(triples),
             confirmed=sum(bool(row) for row in accepted_by_relation),
             failed=sum(not row for row in accepted_by_relation),
             valid_chains=sum(map(len, accepted_by_relation))))
        print(f'{path.name} | {sum(bool(row) for row in accepted_by_relation)}/{len(triples)} 关系 | 已生成 final.json', flush=True)


if __name__ == '__main__':
    main()
