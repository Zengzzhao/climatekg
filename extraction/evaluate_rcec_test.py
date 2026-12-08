"""Run one frozen RCEC configuration and score it against five saved test runs."""

import argparse
from concurrent.futures import ProcessPoolExecutor
from dataclasses import asdict
from hashlib import sha256
from math import isclose
from pathlib import Path
from time import monotonic

from compact_evidence import BEST_FIRST_POOL_CONFIG, bge_path
from evidence_retrieval import FrozenBGE
from rcec_evaluation import (
    COMPARATORS, TOP_K, cache_file, evaluate_paper, files, prepare_embeddings,
    prepare_relation_embeddings, read, save, start_embedder, summarize,
)


def input_id(path, markdown_root):
    markdown = markdown_root / path.parent.parent.name / path.parent.stem / 'full.md'
    inputs = [markdown, path, *(path.with_name(method + '.json') for method in COMPARATORS)]
    return {str(item): sha256(item.read_bytes()).hexdigest() for item in inputs}


def evaluate_job(job):
    path, markdown_root, work, identity, cache_root = job
    checkpoint = work / 'papers' / (cache_file(path, work).stem + '.json')
    if checkpoint.is_file():
        previous = read(checkpoint)
        if previous['identity'] != identity:
            raise ValueError(f'Input changed since scoring {path}')
        return previous['record']
    if cache_root is None:
        prepare_embeddings((path, markdown_root, work))
        prepare_relation_embeddings((path, markdown_root, work))
    record = evaluate_paper(path, markdown_root, cache_root or work)
    save(checkpoint, {'identity': identity, 'record': record})
    return record


def publish(work, manifest, records):
    raw = summarize(records)
    compared = {method: raw[method] for method in COMPARATORS}
    compared['rcec_tuned'] = raw['0']
    labels = ('overall', *sorted(label for label in raw['0'] if label != 'overall'))
    rankings = {}
    for label in labels:
        rankings[label] = {}
        for metric in ('pass_rate', 'recall'):
            best = max(value[label][metric] for value in compared.values())
            rankings[label][metric] = {
                'leaders': [m for m in compared if isclose(compared[m][label][metric], best,
                                                          rel_tol=0., abs_tol=1e-12)],
                'ordered': sorted(compared, key=lambda m: compared[m][label][metric], reverse=True),
            }
    paired = {}
    for method in COMPARATORS:
        gained = sum(v['0'][0] and not v[method][0] for _, rows in records for _, _, v in rows)
        lost = sum(v[method][0] and not v['0'][0] for _, rows in records for _, _, v in rows)
        assert gained - lost == raw['0']['overall']['passed'] - raw[method]['overall']['passed']
        paired[method] = {'rcec_only_passed': gained, 'comparator_only_passed': lost}
    summary = dict(
        papers=len(records), evaluable_relations=raw['0']['overall']['relations'],
        configuration=manifest['configuration'], config_sha256=manifest['config_sha256'],
        top_k=TOP_K, metrics=compared, rankings=rankings, paired_relation_passes=paired,
        coverage='NFC and whitespace normalized, full reference fragment contained in a returned unit.',
        relation_pass='At least one complete annotated chain is covered.',
        evidence_recall='Mean per-relation recall over the union of distinct annotated fragments.',
    )
    save(work / 'test_comparison.json', summary)
    print(f"Test: {summary['papers']} papers, {summary['evaluable_relations']} relations", flush=True)
    for method, metrics in compared.items():
        row = metrics['overall']
        print(f"{method:>15} {row['passed']}/{row['relations']} "
              f"pass {row['pass_rate']:.3%} recall {row['recall']:.3%}", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--test-root', type=Path, default=Path.home() / 'Desktop/data/test')
    parser.add_argument('--markdown-root', type=Path, default=Path.home() / 'Desktop/毕设论文/数据集md')
    parser.add_argument('--work', type=Path, required=True)
    parser.add_argument('--bge-dir', type=Path)
    parser.add_argument('--workers', type=int, choices=(1, 2), default=2)
    parser.add_argument('--cache-root', type=Path, help='Reuse embeddings from a matching test run')
    args = parser.parse_args()
    args.work.mkdir(parents=True, exist_ok=True)
    (args.work / 'papers').mkdir(exist_ok=True)
    if args.cache_root is None:
        (args.work / 'embeddings').mkdir(exist_ok=True)
    configuration = asdict(BEST_FIRST_POOL_CONFIG)
    config_path = args.work / 'rcec_tuned_parameters.json'
    paths = files(args.test_root)
    identities = [input_id(path, args.markdown_root) for path in paths]
    manifest = dict(
        data_root=str(args.test_root.resolve()), configuration=configuration,
        model=FrozenBGE.model, model_revision=FrozenBGE.revision,
        model_checksums=FrozenBGE.checksums, top_k=TOP_K,
        inputs=dict(zip((str(p) for p in paths), identities, strict=True)),
    )
    if args.cache_root is not None:
        source_manifest = read(args.cache_root / 'manifest.json')
        cached_inputs = source_manifest['inputs']
        config_keys = ('role_profile', 'query_style', 'strategy', 'chars', 'sentences')
        if (any(source_manifest.get(key) != manifest[key] for key in ('model', 'model_revision', 'model_checksums'))
                or any(source_manifest['configuration'][key] != configuration[key] for key in config_keys)
                or any(cached_inputs.get(str(path), {}).get(file) != digest
                       for path, files_hashes in zip(paths, identities, strict=True)
                       for file, digest in files_hashes.items())):
            raise ValueError('The embedding cache does not match the test inputs, model, and query configuration')
        manifest['embedding_cache_root'] = str(args.cache_root.resolve())
    if config_path.exists() and read(config_path) != configuration:
        raise ValueError('Use a new directory for the final RCEC configuration')
    save(config_path, configuration)
    manifest['config_sha256'] = sha256(config_path.read_bytes()).hexdigest()
    manifest_path = args.work / 'manifest.json'
    if manifest_path.is_file():
        if read(manifest_path) != manifest:
            raise ValueError('The test inputs or frozen configuration differ from the existing run')
    else:
        save(manifest_path, manifest)
    started = monotonic()
    jobs = ((p, args.markdown_root, args.work, identity, args.cache_root)
            for p, identity in zip(paths, identities, strict=True))
    executor_options = {'max_workers': args.workers}
    if args.cache_root is None:
        executor_options.update(initializer=start_embedder, initargs=(bge_path(args.bge_dir),))
    with ProcessPoolExecutor(**executor_options) as executor:
        records = []
        for i, record in enumerate(executor.map(evaluate_job, jobs), 1):
            records.append(record)
            if i <= 3 or i % 20 == 0 or i == len(paths):
                print(f'Test: {i}/{len(paths)} papers, {monotonic() - started:.0f}s', flush=True)
    save(args.work / 'test_scores_per_relation.json', records)
    publish(args.work, manifest, records)


if __name__ == '__main__':
    main()
