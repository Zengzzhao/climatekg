"""Find and validate evidence chains for relations with empty final evidence."""
import argparse
import json
import sys
from pathlib import Path
from uuid import uuid4

from openai import APIError

from compare_evidence_methods import ASSEMBLY_PROMPT, FULLTEXT_PROMPT, evidence_pool, locate, read_json
from experiments.migrated_baseline.run import save
from extract_md_deepseek import load_extraction_candidates, public_relation
from fresh_validator_final import fresh_request, judge_fresh
from llm_backend import add_backend_argument, configure_backend, openai_client


def process_relation(client, model, triple, method_outputs, markdown, audit_dir, index, rounds):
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
        unique = {' '.join(span['text'].split()): span for span in spans}
        key = frozenset(unique)
        if not key or key in seen:
            return
        seen.add(key)
        fragments = sorted(unique.values(), key=lambda span: (span['start'], span['end']))
        verdict = judge_fresh(client, model, triple, fragments, audit_dir, index, counter)
        attempts.append(dict(origin=origin, evidence=[span['text'] for span in fragments],
                             verdict=verdict['verdict'], reason=verdict['reason']))
        if verdict['verdict'] == 'valid':
            accepted.append(attempts[-1]['evidence'])

    # Search the source paper first. Retrieved evidence is a fallback after the
    # configured full-text rounds have failed to produce a validator-approved chain.
    for round_index in range(1, rounds + 1):
        if accepted:
            break
        response, proposals = fresh_request(
            client, model, candidate, FULLTEXT_PROMPT,
            dict(round=round_index, previous_attempts=attempts, markdown=markdown))
        save(audit_dir / 'assembly' / f'{index:03}-fulltext-{round_index:02}-{uuid4().hex}.json',
             dict(candidate=candidate, response=response.model_dump(), proposals=proposals))
        chains = proposals.get('chains')
        if (not isinstance(chains, list) or any(not isinstance(chain, list) or not chain
                or any(not isinstance(item, str) for item in chain) for chain in chains)):
            raise ValueError(f'Malformed full-text chains for relation {index}')
        for chain in chains:
            check(chain, 'fulltext')
    if not accepted and pool:
        response, proposals = fresh_request(
            client, model, candidate, ASSEMBLY_PROMPT,
            dict(excerpts=[{key: unit[key] for key in ('id', 'text', 'start', 'end')}
                           for unit in pool.values()]))
        save(audit_dir / 'assembly' / f'{index:03}-pool-{uuid4().hex}.json',
             dict(candidate=candidate, response=response.model_dump(), proposals=proposals))
        chains = proposals.get('chains')
        if (not isinstance(chains, list) or any(not isinstance(chain, list) or not chain
                or any(not isinstance(uid, str) or uid not in pool for uid in chain) for chain in chains)):
            raise ValueError(f'Malformed pool chains for relation {index}')
        for chain in chains:
            check([pool[uid]['text'] for uid in chain], 'six_methods')
    return accepted


def aligned_method_evidence(directory, markdown, payload):
    rows = {method: [] for method in ('bge', 'bm25', 'hybrid', 'hybrid+rerank', 'llm', 'rcec')}
    source_rows = [{key: value for key, value in row.items() if key not in ('evidence', 'valid')}
                   for row in payload['relations']]
    for method in rows:
        data = read_json(directory / f'{method}.json')
        saved_rows = [{key: value for key, value in row.items() if key not in ('evidence', 'valid')}
                      for row in data.get('relations', [])]
        if saved_rows != source_rows:
            raise ValueError(f'{method}.json candidates do not match source JSON')
        for relation in data['relations']:
            evidence = relation.get('evidence')
            if not isinstance(evidence, list) or any(not isinstance(item, str) for item in evidence):
                raise ValueError(f'{method}.json has malformed evidence')
            rows[method].append([span for item in evidence if (span := locate(item, markdown))])
    return [{method: rows[method][i] for method in rows} for i in range(len(payload['relations']))]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--rounds', type=int, default=5)
    parser.add_argument('--start-year', default='2021')
    parser.add_argument('--year', help='process only this year directory')
    add_backend_argument(parser)
    args = parser.parse_args()
    backend = configure_backend(args)
    desktop = Path('/Users/zengzizhao/Desktop')
    root = desktop / 'extract'
    markdown_root = desktop / '毕设论文/数据集md'
    audit_root = Path(__file__).resolve().parent.parent / 'outputs/complete_invalid_final'
    files = []
    for year in sorted(root.iterdir()):
        if year.name < args.start_year or not year.is_dir():
            continue
        if args.year and year.name != args.year:
            continue
        for paper in sorted(path for path in year.iterdir() if path.is_dir()):
            final_path = paper / 'final.json'
            if not final_path.is_file():
                continue
            payload = read_json(final_path)
            if any(row.get('valid') is False and row.get('evidence') == [] for row in payload.get('relations', [])):
                files.append((year.name, paper, final_path, payload))

    target_count = sum(sum(row.get('valid') is False and row.get('evidence') == []
                           for row in payload['relations']) for _, _, _, payload in files)
    print(f'backend={backend.name} model={backend.model} papers={len(files)} relations={target_count}', flush=True)
    totals = {'valid': 0, 'remaining': 0, 'papers': 0}
    for year, paper, final_path, payload in files:
        markdown_path = markdown_root / year / paper.stem / 'full.md'
        markdown = markdown_path.read_bytes().decode('utf-8')
        rows = aligned_method_evidence(paper, markdown, payload)
        candidate_payload = dict(payload, relations=[
            {**{key: value for key, value in row.items() if key != 'valid'}, 'evidence': []}
            for row in payload['relations']])
        triples = load_extraction_candidates(candidate_payload)['kg_extraction_triplets']
        audit_dir = audit_root / year / paper.name
        changed = False
        with openai_client(api_key=backend.api_key, base_url=backend.base_url, timeout=180, max_retries=2) as client:
            for index, (row, triple, method_output) in enumerate(zip(payload['relations'], triples, rows, strict=True), 1):
                if row.get('valid') is not False or row.get('evidence') != []:
                    continue
                try:
                    chains = process_relation(client, backend.model, triple, method_output, markdown,
                                              audit_dir, index, args.rounds)
                except APIError as error:
                    print(f'API_ERROR {year}/{paper.name} relation={index} {error!r}', flush=True)
                    chains = []
                if chains:
                    row['evidence'] = chains
                    row['valid'] = True
                    changed = True
                    totals['valid'] += 1
                else:
                    totals['remaining'] += 1
                    print(f'NO_VALID_CHAIN {year}/{paper.name} relation={index}', flush=True)
                if changed:
                    save(final_path, payload)
                    changed = False
                print(f'{year}/{paper.name} relation={index} accepted={len(chains)}', flush=True)
        totals['papers'] += 1
    print(json.dumps(totals, ensure_ascii=False), flush=True)


if __name__ == '__main__':
    main()
