"""Prepare six retrieval channels, apply independent Codex review, and verify exports."""
import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import fcntl
import json
from pathlib import Path
from shutil import copy2
from tempfile import TemporaryDirectory
from threading import Lock

import compare_evidence_methods as base
from experiments.migrated_baseline.run import save
from extract_md_deepseek import load_extraction_candidates
from llm_backend import add_backend_argument, configure_backend, openai_client
from validation_agent import validate_relation_conditions


ROOT = base.ROOT
PROTOCOL = 'six_method_top12_codex_reviewed'
METHOD_FILES = tuple(f'{method}.json' for method in base.METHODS)


def existing_attempts(work, relation_index):
    path = work / 'chain_checks' / f'{relation_index:03}.json'
    return base.read_json(path)['attempts']


def chain_key(evidence):
    return frozenset(' '.join(text.split()) for text in evidence)


def reviewer_input(context, review_round):
    payload, _, identity, work, _, markdown_path = context
    relations = []
    for position, row in enumerate(payload['relations'], 1):
        outcome_path = work / 'review_outcomes' / f'{position:03}.json'
        outcome = base.read_json(outcome_path) if outcome_path.exists() else {}
        if outcome.get('complete'):
            continue
        pool = existing_attempts(work, position)
        attempts = [
            dict(attempt_index=index, fragments=[
                {key: span[key] for key in ('start', 'end', 'text')} for span in item['fragments']
            ])
            for index, item in enumerate(pool, 1) if item['verdict'] == 'valid'
        ]
        rejected = [
            dict(spans=[[span['start'], span['end']] for span in item['fragments']], reason=item['reason'],
                 missing_evidence=item['missing_evidence'], search_queries=item['search_queries'])
            for item in (*pool, *outcome.get('supplements', [])) if item['verdict'] == 'invalid'
        ]
        relations.append(dict(relation_index=position, candidate=base.candidate_record(row),
                              attempts=attempts, prior_rejections=rejected))
    return dict(paper_id=identity['paper_id'], markdown_path=str(markdown_path),
                title=payload['title'], review_round=review_round, relations=relations)


def strict_excerpt(text, markdown):
    if not isinstance(text, str):
        raise ValueError('review quotation must be a string')
    fragment = base.locate(text, markdown)
    if not fragment:
        raise ValueError(f'Could not locate review quotation: {text[:120]}')
    return fragment


def relate_review(expect, response, markdown):
    if response['relation_index'] != expect['relation_index']:
        raise ValueError('Review relation index does not match')
    decisions = response['decisions']
    keys = [row['attempt_index'] for row in decisions]
    if len(keys) != len(set(keys)) or set(keys) != {row['attempt_index'] for row in expect['attempts']}:
        raise ValueError('Review must decide every Validator-valid pool chain exactly once')
    if any(type(row['accepted']) is not bool or not row['reason'].strip() for row in decisions):
        raise ValueError('Every chain review must contain a boolean verdict and reason')
    label, reason = response['label'], response['reason']
    if label not in ('confirmed', 'unsupported', 'unconfirmed') or not reason.strip():
        raise ValueError('Invalid relation review label or reason')
    counterevidence = [strict_excerpt(text, markdown) for text in response['counterevidence']]
    if label == 'unsupported' and not counterevidence:
        raise ValueError('Unsupported label requires contrary evidence in the paper')
    if len(response['supplements']) > 6:
        raise ValueError('Up to six supplemental chains can be submitted per round')
    proposals = []
    for proposal in response['supplements']:
        if not proposal['reason'].strip() or not 1 <= len(proposal['evidence']) <= 6:
            raise ValueError('A supplemental chain requires original evidence and a review reason')
        fragments = sorted(
            (strict_excerpt(text, markdown) for text in proposal['evidence']),
            key=lambda item: (item['start'], item['end']))
        unique = {item['text']: item for item in fragments}
        proposals.append(dict(fragments=list(unique.values()), evidence=list(unique), reason=proposal['reason']))
    accepted = any(row['accepted'] for row in decisions)
    if (accepted or bool(proposals)) != (label == 'confirmed'):
        raise ValueError('Confirmed review requires a supported pool chain or a supplemental chain')
    if accepted and proposals:
        raise ValueError('Full-text supplements are needed only when no pool chain was accepted')
    return decisions, proposals, counterevidence


def verify_validator_record(item, row, work, markdown):
    evidence = [span['text'] for span in item['fragments']]
    for span in item['fragments']:
        base.verify_span(span, markdown)
    key = item['validator_request']
    request = base.read_json(work / 'api_requests' / f'{key}.json')
    response = base.read_json(work / 'api_calls' / f'{key}.json')
    sent = json.loads(request['messages'][-1]['content'])
    choice = response['choices'][0]
    actual_candidate = {field if not field.endswith('_entity') else field + '_instance': value
                        for field, value in base.candidate_record(row).items()}
    if (not evidence or base.fingerprint(request) != key or item['evidence'] != evidence
            or [unit['text'] for unit in sent['evidence']] != evidence
            or any(sent['candidate'][name] != value for name, value in actual_candidate.items())
            or choice['finish_reason'] != 'stop' or response['id'] != item['response_id']
            or json.loads(choice['message']['content'])['verdict'] != item['verdict']):
        raise ValueError('Validator evidence audit does not match actual request and response')


def reviewed_chains(items):
    """Remove repeated chains and exact supersets after both reviews pass."""
    keys = [chain_key(item['evidence']) for item in items]
    return [item for i, item in enumerate(items)
            if keys[i] not in keys[:i] and not any(other < keys[i] for other in keys)]


def apply_relation(context, triple, expect, response, source, client, model, cache):
    _, markdown, _, work, _, _ = context
    position = expect['relation_index']
    decisions, proposals, counterevidence = relate_review(expect, response, markdown)
    path = work / 'review_outcomes' / f'{position:03}.json'
    prior = base.read_json(path) if path.exists() else dict(rounds=[], supplements=[])
    if prior.get('complete'):
        return
    pool = existing_attempts(work, position)
    round_review = dict(source=source, response=response, decisions=decisions)
    accepted = [dict(pool[item['attempt_index'] - 1], review_reason=item['reason'], review_source=source)
                for item in decisions if item['accepted']]
    seen = {chain_key(item['evidence']) for item in (*pool, *prior['supplements'])}
    new_attempts = 0
    for proposal in proposals:
        key = chain_key(proposal['evidence'])
        if key in seen:
            continue
        seen.add(key)
        result = cache.run(lambda: validate_relation_conditions(
            client, model, dict(triple, evidence=proposal['evidence'])))
        attempt = dict(origin='codex_fulltext', evidence=proposal['evidence'], fragments=proposal['fragments'],
                       review_reason=proposal['reason'], review_source=source,
                       validator_request=cache.current.last.stem, **result)
        prior['supplements'].append(attempt)
        new_attempts += 1
    accepted.extend(item for item in prior['supplements'] if item['verdict'] == 'valid')
    prior['rounds'].append(round_review)
    complete = bool(accepted) or not proposals or not new_attempts
    label = 'confirmed' if accepted else response['label'] if response['label'] != 'confirmed' else 'unconfirmed'
    prior.update(relation_index=position, candidate=expect['candidate'], complete=complete,
                 label=label, accepted=reviewed_chains(accepted), reason=response['reason'],
                 review_source=source, counterevidence=counterevidence)
    save(path, prior)


def paper_export(context):
    from reviewed_evidence_prepare import verify_method_exports

    payload, markdown, identity, work, destination, _ = context
    staged = work / 'exports'
    candidates = payload['relations']
    final, reference = [], []
    labels = dict(confirmed=0, unsupported=0, unconfirmed=0)
    for position, row in enumerate(candidates, 1):
        outcome_path = work / 'review_outcomes' / f'{position:03}.json'
        if not outcome_path.is_file():
            return None
        outcome = base.read_json(outcome_path)
        if not outcome['complete']:
            return None
        if outcome['candidate'] != base.candidate_record(row):
            raise ValueError('Review candidate does not match source JSON')
        pool = existing_attempts(work, position)
        source = outcome['review_source']
        eligible = {pool[item['attempt_index'] - 1]['validator_request'] for item in
                    outcome['rounds'][-1]['decisions'] if item['accepted']}
        eligible.update(item['validator_request'] for item in outcome['supplements']
                        if item['verdict'] == 'valid')
        evidence = []
        chains = []
        for i, item in enumerate(outcome['accepted'], 1):
            verify_validator_record(item, row, work, markdown)
            if item['verdict'] != 'valid' or item['validator_request'] not in eligible or not item['review_reason']:
                raise ValueError('Final chain must pass both reviews')
            evidence.append(item['evidence'])
            chains.append(dict(
                chain_id=f'{position:03}-ref-{i:02}',
                fragments=[{key: span[key] for key in ('text', 'start', 'end')} for span in item['fragments']],
                review_source=item['review_source'], reason=item['review_reason'],
                validator_request=item['validator_request'], response_id=item['response_id']))
        label = outcome['label']
        if (label == 'confirmed') != bool(chains):
            raise ValueError('Reference label differs from accepted reviewed chains')
        labels[label] += 1
        reference.append(dict(paper_id=identity['paper_id'], relation_index=position,
                              candidate=base.candidate_record(row), label=label, chains=chains,
                              reason=outcome['reason'], review_source=source,
                              review_evidence=outcome['counterevidence'], audit=base.file_record(outcome_path)))
        final.append(evidence)

    verify_method_exports(context)
    save(staged / 'final.json', base.publication_payload(payload, final, final=True))
    reference_path = work / 'reference.json'
    save(reference_path, dict(protocol=PROTOCOL, paper_id=identity['paper_id'],
                              fingerprints=identity, relations=reference))
    hashes = {name: base.digest(staged / name) for name in sorted(base.EXPORT_NAMES)}
    existing = ({p.name for p in destination.iterdir()} if destination.is_dir() else set())
    six_methods_match = (
        existing == set(METHOD_FILES)
        and all(base.digest(destination / name) == hashes[name] for name in METHOD_FILES)
    )
    if six_methods_match:
        copy2(staged / 'final.json', destination / 'final.json')
    elif (existing != set(base.EXPORT_NAMES)
          or any(not (destination / name).is_file() or base.digest(destination / name) != digest
                 for name, digest in hashes.items())):
        base.publish(staged, destination)
    record = dict(identity=identity, directory=str(destination), sha256=hashes,
                  reference_annotations=base.file_record(reference_path), candidate_count=len(candidates),
                  reference_chains=sum(map(len, final)), **labels)
    save(work / 'completed.json', record)
    print(f'正式发布 {destination.name} | {labels["confirmed"]}/{len(candidates)} 条关系', flush=True)
    return record


def completion(context):
    _, _, identity, work, destination, _ = context
    path = work / 'completed.json'
    if not path.exists():
        return None
    info = base.read_json(path)
    references = info['reference_annotations']
    if (info['identity'] != identity or info['directory'] != str(destination)
            or not destination.is_dir() or {p.name for p in destination.iterdir()} != base.EXPORT_NAMES
            or set(info['sha256']) != base.EXPORT_NAMES
            or any(not (destination / name).is_file() or base.digest(destination / name) != digest
                   for name, digest in info['sha256'].items())
            or base.digest(Path(references['path'])) != references['sha256']):
        raise ValueError(f'Completed outputs changed on disk: {destination}')
    return info


def apply_review(context, review, source, backend, review_round, relation_indices=None, *, usage=None):
    payload, _, identity, work, _, _ = context
    if review['paper_id'] != identity['paper_id']:
        raise ValueError('Review targets the wrong paper')
    with (work / 'run.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        done = completion(context)
        if done:
            return done
        if not (work / 'prepared.json').is_file():
            raise ValueError('Evidence preparation is incomplete')
        request = reviewer_input(context, review_round)
        expected = {r['relation_index']: r for r in request['relations']}
        if relation_indices is not None:
            expected = {index: row for index, row in expected.items() if index in relation_indices}
        responses = {r['relation_index']: r for r in review['relations']}
        if len(review['relations']) != len(responses) or not expected.keys() <= responses.keys():
            raise ValueError('Review omitted or repeated source relation indices')
        proof = dict(source=source, review=review)
        if usage:
            proof['codex_usage'] = usage
        save(work / 'codex_reviews' / f'review-{review_round:03}-{base.fingerprint(proof)[:12]}.json', proof)
        if expected:
            from reviewed_evidence_prepare import ReviewedRequestCache

            triples = load_extraction_candidates(payload)['kg_extraction_triplets']
            with openai_client(api_key=backend.api_key, base_url=backend.base_url, timeout=180, max_retries=2) as client:
                cache = ReviewedRequestCache(client, work)
                for index, row in expected.items():
                    apply_relation(context, triples[index - 1], row, responses[index], source,
                                   client, backend.model, cache)
        return paper_export(context)


def publish_retrieval(work, destination):
    staged = work / 'exports'
    if destination.is_dir() and not destination.is_symlink() and all(
        (destination / name).is_file() and base.digest(destination / name) == base.digest(staged / name)
        for name in METHOD_FILES
    ):
        return
    with TemporaryDirectory(prefix='retrieve-', dir=work) as directory:
        six_files = Path(directory)
        for name in METHOD_FILES:
            copy2(staged / name, six_files / name)
        base.publish(six_files, destination)


def prepare_one(context, backend, workers, models, model_lock, stage):
    from reviewed_evidence_prepare import prepare_paper, retrieve_paper

    work = context[3]
    work.mkdir(parents=True, exist_ok=True)
    with (work / 'run.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if stage == 'retrieve':
            retrieve_paper(context, backend, workers, models, model_lock)
            publish_retrieval(work, context[4])
            print(f'六路取证完成 {context[4].name}', flush=True)
        else:
            already_prepared = (work / 'prepared.json').is_file()
            prepare_paper(context, backend, workers, models, model_lock)
            if not already_prepared:
                print(f'准备完成 {context[4].name}', flush=True)


def prepare_all(contexts, backend, workers, paper_workers, stage):
    failures = {}
    models, model_lock = [], Lock()
    with ThreadPoolExecutor(max_workers=paper_workers) as executor:
        jobs = {executor.submit(prepare_one, context, backend, workers, models, model_lock, stage): context
                for context in contexts}
        for job in as_completed(jobs):
            context = jobs[job]
            try:
                job.result()
            except Exception as error:
                failures[context[2]['paper_id']] = dict(file=context[4].name, error=str(error))
                print(f'准备失败 {context[4].name}: {type(error).__name__}: {error}', flush=True)
    return failures


def write_retrieval_manifest(paths, contexts, failures, args):
    papers, pending = [], []
    for path, context in zip(paths, contexts, strict=True):
        payload, _, identity, work, destination, markdown_path = context
        if identity['paper_id'] in failures:
            continue
        receipt = work / 'retrieved.json'
        if not receipt.is_file() or not all((destination / name).is_file() for name in METHOD_FILES):
            pending.append(str(path))
            continue
        methods = {method: base.file_record(destination / f'{method}.json') for method in base.METHODS}
        checksum = base.read_json(receipt)['sha256']
        if any(record['sha256'] != checksum[f'exports/{method}.json'] for method, record in methods.items()):
            pending.append(str(path))
            continue
        papers.append(dict(
            paper_id=identity['paper_id'], candidate_count=len(payload['relations']),
            source_json=base.file_record(path), markdown=base.file_record(markdown_path),
            retrieval_receipt=base.file_record(receipt),
            semantic_units=base.file_record(work / 'units.json'),
            evidence_offsets=base.file_record(work / 'extractions.json'),
            evidence_directory=str(destination), methods=methods,
        ))
    suffix = '' if args.limit is None and args.offset == 0 else f'.{args.offset}-{len(paths)}'
    path = args.work_root / f'retrieval_manifest{suffix}.json'
    save(path, dict(protocol=base.PROTOCOL, stage='retrieve', complete=not failures and not pending,
                    next_stage='codex', papers=papers, pending=pending, failures=failures))
    print(f'六路取证完成 {len(papers)}/{len(contexts)} 篇 | {path.resolve()}', flush=True)
    return pending


def run_config(backend):
    config = base.configuration(backend)
    config['review_protocol'] = PROTOCOL
    config['reference_source'] = 'Independent Codex full-text review'
    return config


def load_contexts(args, config):
    paths = sorted(path for path in args.input_root.resolve().glob('*.json') if path.is_file())
    selected = paths[args.offset:][:args.limit]
    if not selected:
        raise ValueError('No candidate files matched')
    work_root = args.work_root.resolve()
    output_root = args.output_root.resolve()
    contexts = []
    for path in selected:
        payload, markdown, identity, _, destination, markdown_path = base.paper_context(
            path, args.markdown_root.resolve(), output_root, work_root, config)
        identity['protocol'] = PROTOCOL
        # Export filenames are unique even when two source records share a DOI.
        identity['paper_id'] = 'paper-' + base.fingerprint(path.name)[:24]
        work = work_root / 'audit' / identity['paper_id'] / base.fingerprint(identity)
        contexts.append((payload, markdown, identity, work, destination, markdown_path))
    return selected, contexts


def write_manifest(paths, contexts, work_root, config):
    papers, pending = [], []
    for path, context in zip(paths, contexts, strict=True):
        payload, _, identity, work, destination, markdown_path = context
        record = completion(context)
        if record is None:
            pending.append(dict(source_json=str(path), prepared=(work / 'prepared.json').is_file(),
                                candidate_count=len(payload['relations'])))
            continue
        papers.append(dict(
            **record, paper_id=identity['paper_id'], title=payload['title'], doi=payload['doi'],
            source_json=base.file_record(path), markdown=base.file_record(markdown_path),
            official_result_directory=str(destination), audit_directory=str(work),
            semantic_units=base.file_record(work / 'units.json'),
            results={name: base.file_record(destination / name) for name in sorted(base.EXPORT_NAMES)}))
    workflow = ('reviewed_evidence_batch.py', 'reviewed_evidence_prepare.py',
                'reviewed_evidence_review.py', 'codex_review_runner.py')
    result = dict(protocol=PROTOCOL, configuration=config, complete=not pending, papers=papers, pending=pending,
                  workflow_sha256={name: base.digest(ROOT / name) for name in workflow})
    path = work_root / ('manifest.json' if not pending else 'progress.json')
    save(path, result)
    print(f'已发布 {len(papers)}/{len(contexts)} 篇 | {path}', flush=True)
    return result


def main():
    desktop = Path.home() / 'Desktop'
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('stage', choices=('retrieve', 'prepare', 'review', 'apply', 'status'),
                        help='retrieve exports the six methods for handoff to Codex')
    parser.add_argument('--input-root', type=Path, default=desktop / '数据/2024')
    parser.add_argument('--markdown-root', type=Path, default=desktop / '毕设论文/数据集md/2024')
    parser.add_argument('--output-root', type=Path, default=desktop / 'extract/2024')
    parser.add_argument('--work-root', type=Path, default=ROOT.parent / 'outputs/rcec_reviewed_2024')
    parser.add_argument('--limit', type=int)
    parser.add_argument('--offset', type=int, default=0)
    parser.add_argument('--workers', type=int, default=2, help='Concurrent model requests per paper')
    parser.add_argument('--paper-workers', type=int, default=8)
    parser.add_argument('--review-workers', type=int, default=4)
    parser.add_argument('--watch-preparation', action='store_true')
    parser.add_argument('--review-input', type=Path)
    parser.add_argument('--model')
    parser.add_argument('--base-url')
    add_backend_argument(parser)
    args = parser.parse_args()
    if min(args.workers, args.paper_workers, args.review_workers) < 1 or args.offset < 0:
        parser.error('Worker counts must be positive and offset must be nonnegative')
    if args.limit is not None and args.limit < 1:
        parser.error('Limit must be positive')
    backend = configure_backend(args)
    config = run_config(backend)
    paths, contexts = load_contexts(args, config)
    if args.stage in ('retrieve', 'prepare'):
        failures = prepare_all(contexts, backend, args.workers, args.paper_workers, args.stage)
        if args.stage == 'retrieve':
            pending = write_retrieval_manifest(paths, contexts, failures, args)
            if pending and not failures:
                raise SystemExit('Some published retrievals could not be verified. See the retrieval manifest.')
        if failures:
            filename = 'prepare_failures.json' if args.stage == 'prepare' else f'{args.stage}_failures.json'
            save(args.work_root / filename, failures)
            raise SystemExit(1)
    if args.stage == 'apply':
        if len(contexts) != 1 or args.review_input is None:
            parser.error('apply requires --limit 1 and --review-input')
        review = base.read_json(args.review_input)
        apply_review(contexts[0], review, 'Codex assistant, independent full-text review', backend, 1)
    elif args.stage == 'review':
        from reviewed_evidence_review import review_all

        failures = review_all(contexts, backend, args.review_workers, args.watch_preparation)
        if failures:
            save(args.work_root / 'review_failures.json', failures)
            if args.limit is None and args.offset == 0:
                write_manifest(paths, contexts, args.work_root.resolve(), config)
            raise SystemExit(1)
    if args.stage == 'status' or (args.stage == 'review' and args.limit is None and args.offset == 0):
        write_manifest(paths, contexts, args.work_root.resolve(), config)


if __name__ == '__main__':
    main()
