"""Reproduce ablations A, B, and C for the final RCEC test run."""

import argparse
from dataclasses import asdict, replace
from hashlib import sha256
import json
from pathlib import Path
from time import monotonic

import numpy as np

from compact_evidence import BEST_FIRST_POOL_CONFIG, CompactEvidenceIndex
from evaluate_rcec_test import input_id
from evidence_retrieval import endpoint_names, retrieval_query
from rcec_evaluation import (
    TOP_K, CachedBGE, cache_file, files, load_paper, read, relation_cache, relation_query,
    save, score, summarize,
)

VARIANTS = ('A', 'B', 'C')
METRICS = ('pass_rate', 'recall')


class SharedConditionIndex(CompactEvidenceIndex):
    """Each layer receives the same relation-level RRF vector."""

    def facets_for(self, candidate):
        query = relation_query(candidate)
        return [(label, query, None) for label, _, _ in super().facets_for(candidate)]

    def facet_affinities(self, candidate, anchors):
        original = self.config
        # The relation-level query already serves as the shared query.
        # Condition-specific endpoint, formula, and cue weights cannot vary across layers.
        self.config = replace(original, relation_weight=0., attribution_weight=0.,
                              causal_weight=0., context_weight=0., result_weight=0.)
        try:
            labels, scores = super().facet_affinities(candidate, anchors)
        finally:
            self.config = original
        if not np.all(scores == scores[0]):
            raise ValueError('Shared scoring must give every layer the same scores')
        return labels, scores


class AblationIndex(CompactEvidenceIndex):
    independent_units = False

    def rank_chains(self, base, affinity, overlap, graph, available, limit):
        if not self.independent_units:
            return super().rank_chains(base, affinity, overlap, graph, available, limit)

        candidates = set()
        for row in affinity:
            candidates.update([i for i in np.argsort(-row, kind='stable') if available[i]][:self.config.beam])
        relevance = .5 * base + .5 * affinity.max(axis=0)
        ranked = sorted(candidates, key=lambda i: (-relevance[i], i))
        selected = []
        seen = set()
        for i in ranked:
            uid = self.units[i].id
            if uid not in seen:
                selected.append((float(relevance[i]), i))
                seen.add(uid)
            if len(selected) == limit:
                break
        return self.ranked_units(selected)


def rank_and_score(index, candidate, query, chains, limit):
    units = [unit for _, unit in index.rank(candidate, query, limit=limit)]
    assert len(units) <= limit and len({unit.id for unit in units}) == len(units)
    return score(chains, [unit.text for unit in units])


def evaluate_paper(path, args, config, archived_rows, verify_full):
    markdown_path, positions, references, candidates, _ = load_paper(path, args.markdown_root)
    markdown = markdown_path.read_bytes().decode('utf-8')
    embedder = CachedBGE(cache_file(path, args.cache_root), [relation_cache(path, args.cache_root)])
    if sha256(markdown.encode()).hexdigest() != embedder.markdown_sha256:
        raise ValueError(f'The embedding cache differs from {markdown_path}')
    common = AblationIndex(markdown, embedder, config=config)
    shared = SharedConditionIndex(markdown, embedder, config=config)
    without_connection = replace(config, edge=0.)
    rows = []
    for position, chains, candidate, archived in zip(
            positions, references, candidates, archived_rows, strict=True):
        query = retrieval_query(candidate)
        if (position + 1, candidate['relation']) != tuple(archived[:2]):
            raise ValueError(f'Mismatched candidate in the archived full model: {path}')
        full = tuple(archived[2]['0'])
        if verify_full and rank_and_score(common, candidate, query, chains, TOP_K) != full:
            raise ValueError(f'Full-model replay differs from the archived score: {path}, row {position + 1}')
        assert full[2] == len(frozenset.union(*chains))
        a = rank_and_score(shared, candidate, query, chains, TOP_K)
        common.independent_units = True
        b = rank_and_score(common, candidate, query, chains, TOP_K)
        common.independent_units = False
        common.config = without_connection
        # The edge weight only changes path extensions. Reuse the identical unit scores.
        source, target = endpoint_names(candidate)
        key = source, target, candidate['relation'], query
        common.features[(*key, without_connection)] = common.features[(*key, config)]
        c = rank_and_score(common, candidate, query, chains, TOP_K)
        common.config = config
        common.features.clear()
        shared.features.clear()
        rows.append([position + 1, candidate['relation'], min(map(len, chains)),
                     {'full': full, 'A': a, 'B': b, 'C': c}])
    return rows


def grouped(records, min_length):
    return [[path, [[i, label, data] for i, label, shortest, data in rows if shortest >= min_length]]
            for path, rows in records]


def confidence_intervals(records):
    rng = np.random.default_rng(20261208)
    draws = rng.integers(0, len(records), size=(20000, len(records)))
    counts = np.asarray([len(rows) for _, rows in records])
    denominators = counts[draws].sum(axis=1)
    effects = {}
    for variant in VARIANTS:
        paired = np.zeros((len(records), 2))
        for i, (_, rows) in enumerate(records):
            for _, _, scores in rows:
                full, changed = scores['full'], scores[variant]
                paired[i] += (full[0] - changed[0], full[1] / full[2] - changed[1] / changed[2])
        delta = paired.sum(axis=0) / counts.sum() * 100
        limits = np.percentile(paired[draws].sum(axis=1) / denominators[:, None] * 100,
                               [2.5, 97.5], axis=0).T
        effects[variant] = {
            metric: {'percentage_points_full_minus_ablation': float(value),
                     'ci95': [float(low), float(high)]}
            for metric, value, (low, high) in zip(METRICS, delta, limits, strict=True)
        }
    return effects


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    desktop = Path.home() / 'Desktop'
    parser.add_argument('--test-root', type=Path, default=desktop / 'data/test')
    parser.add_argument('--markdown-root', type=Path, default=desktop / '毕设论文/数据集md')
    parser.add_argument('--full', type=Path, required=True, help='Output of evaluate_rcec_test.py')
    parser.add_argument('--cache-root', type=Path)
    parser.add_argument('--work', type=Path, required=True)
    args = parser.parse_args()
    args.work.mkdir(parents=True, exist_ok=True)
    (args.work / 'papers').mkdir(exist_ok=True)
    config_path = args.full / 'rcec_tuned_parameters.json'
    config_digest = sha256(config_path.read_bytes()).hexdigest()
    configuration = read(config_path)
    config = BEST_FIRST_POOL_CONFIG
    assert configuration == asdict(config)
    frozen = read(args.full / 'manifest.json')
    assert config_digest == frozen['config_sha256'] and configuration == frozen['configuration']
    args.cache_root = args.cache_root or Path(frozen.get('embedding_cache_root', args.full))
    sources = list(frozen['inputs'])
    historical = dict(read(args.full / 'test_scores_per_relation.json'))
    expected_metrics = read(args.full / 'test_comparison.json')['metrics']['rcec_tuned']
    expected = (338, 2432, 1275)
    assert len(sources) == expected[0] and set(sources) == {str(p) for p in files(args.test_root)}
    assert set(historical) == set(sources)
    inputs = {p: input_id(Path(p), args.markdown_root) for p in sources}
    assert frozen['inputs'] == inputs
    manifest = {
        'config_sha256': config_digest, 'configuration': configuration, 'split': 'test',
        'input_fingerprints_sha256': sha256(json.dumps(inputs, sort_keys=True).encode()).hexdigest(),
        'frozen_baseline': str(args.full.resolve()), 'embedding_cache': str(args.cache_root.resolve()),
        'ablation_code_sha256': sha256(Path(__file__).read_bytes()).hexdigest(),
        'top_k': TOP_K, 'paper_paths': sources, 'workers': 1,
        'variants': {
            'A': 'One relation-level BM25/BGE RRF score, replicated across the original condition layers.',
            'B': f'Union of the top {config.beam} units per condition; rank by 0.5 base + 0.5 max condition.',
            'C': 'Set the positive cross-unit connection reward edge to zero.',
        },
    }
    manifest_path = args.work / 'manifest.json'
    if manifest_path.is_file() and read(manifest_path) != manifest:
        raise ValueError('Run manifest differs from existing checkpoints')
    save(manifest_path, manifest)
    records = []
    started = monotonic()
    for number, source in enumerate(sources, 1):
        checkpoint = args.work / 'papers' / (cache_file(Path(source), args.work).stem + '.json')
        if checkpoint.exists():
            rows = read(checkpoint)
        else:
            rows = evaluate_paper(Path(source), args, config, historical[source], verify_full=number % 29 == 1)
            save(checkpoint, rows)
        records.append([source, rows])
        if number == 1 or number % 20 == 0 or number == len(sources):
            print(f'A/B/C {number}/{len(sources)} test papers, {monotonic() - started:.0f}s', flush=True)
    all_records, multi = grouped(records, 1), grouped(records, 2)
    totals = summarize(all_records)
    assert totals['full'] == expected_metrics
    subsets = {}
    for name, subset in [('all', all_records), ('multi_fragment', multi)]:
        metrics = summarize(subset)
        subsets[name] = dict(papers=sum(bool(rows) for _, rows in subset),
                             relations=metrics['full']['overall']['relations'],
                             metrics=metrics, paired_effects=confidence_intervals(subset))
        for variant, scores in metrics.items():
            row = scores['overall']
            print(f"{name} {variant}: {row['passed']}/{row['relations']} "
                  f"{row['pass_rate']:.3%} {row['recall']:.3%}", flush=True)
    assert (subsets['all']['relations'], subsets['multi_fragment']['relations']) == expected[1:]
    save(args.work / 'per_relation.json', records)
    save(args.work / 'ablation_comparison.json', dict(manifest=manifest, subsets=subsets))


if __name__ == '__main__':
    main()
