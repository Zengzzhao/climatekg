"""Offline RCEC evidence scoring and reusable BGE embeddings for the final benchmark."""

from collections import Counter, defaultdict
from hashlib import sha256
import json
import unicodedata

import numpy as np

from compact_evidence import BEST_FIRST_POOL_PACK, CompactEvidenceIndex
from evidence_chunking import sentence_ranges
from evidence_index import reading_form
from evidence_retrieval import FrozenBGE, endpoint_names, retrieval_query
from extract_md_deepseek import load_extraction_candidates

COMPARATORS = ('bge', 'bm25', 'hybrid', 'hybrid+rerank', 'llm')
FIELDS = ('source_entity', 'source_entity_type', 'relation', 'target_entity', 'target_entity_type')
TOP_K = BEST_FIRST_POOL_PACK['limit']
EMBEDDER = None


def read(path):
    return json.loads(path.read_bytes())


def save(path, value):
    temporary = path.with_suffix(path.suffix + '.tmp')
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    temporary.replace(path)


def normalized(text):
    return ' '.join(unicodedata.normalize('NFC', text).split())


def reference(chains):
    unique = tuple(dict.fromkeys(frozenset(filter(None, map(normalized, chain))) for chain in chains))
    if not unique or any(not chain for chain in unique):
        raise ValueError('An evaluable relation must have nonempty reference chains')
    return unique


def score(chains, returned):
    fragments = frozenset(map(normalized, returned))
    gold = frozenset.union(*chains)
    covered = {fragment for fragment in gold if any(fragment in output for output in fragments)}
    return int(any(chain <= covered for chain in chains)), len(covered), len(gold)


def load_paper(path, markdown_root, *, with_methods=False):
    payload = read(path)
    all_rows = payload['relations']
    positions = [i for i, row in enumerate(all_rows) if row['valid'] is True and row['evidence']]
    references = [reference(all_rows[i]['evidence']) for i in positions]
    candidates = load_extraction_candidates(dict(payload, relations=[
        dict({k: v for k, v in all_rows[i].items() if k != 'valid'}, evidence=[]) for i in positions
    ]))['kg_extraction_triplets']
    outputs = {}
    if with_methods:
        for method in COMPARATORS:
            rows = read(path.with_name(method + '.json'))['relations']
            keys = lambda values: [tuple(row[k] for k in FIELDS) for row in values]
            if keys(rows) != keys(all_rows):
                raise ValueError(f'Method candidates differ from the reference: {path} {method}')
            outputs[method] = [rows[i]['evidence'][:TOP_K] for i in positions]
    year = path.parent.parent.name
    markdown = markdown_root / year / path.parent.stem / 'full.md'
    return markdown, positions, references, candidates, outputs


def cache_file(path, work):
    name = '/'.join(path.parts[-3:])
    return work / 'embeddings' / (sha256(name.encode()).hexdigest() + '.npz')


def embedding_key(text, query):
    prefix = 'Represent this sentence for searching relevant passages: ' if query else ''
    return prefix + reading_form(text)


class CachedBGE:
    def __init__(self, path, additions=()):
        with np.load(path, allow_pickle=False) as archive:
            self.markdown_sha256 = str(archive['markdown_sha256'])
            self.cache = dict(zip(archive['keys'].tolist(), archive['vectors'], strict=True))
        for addition in additions:
            with np.load(addition, allow_pickle=False) as archive:
                self.cache.update(zip(archive['keys'].tolist(), archive['vectors'], strict=True))
        self.matrices = {}

    def encode(self, texts, *, query=False):
        key = query, tuple(texts)
        if key not in self.matrices:
            self.matrices[key] = np.stack([self.cache[embedding_key(text, query)] for text in texts])
        return self.matrices[key]


def start_embedder(model):
    global EMBEDDER
    EMBEDDER = FrozenBGE(model)


def relation_query(candidate):
    source, target = endpoint_names(candidate)
    return f'{source or "The current paper"} {candidate["relation"].replace("_", " ")} {target}.'


def relation_cache(path, work):
    return cache_file(path, work).with_suffix('.relations.npz')


def prepare_relation_embeddings(job):
    path, markdown_root, work = job
    destination = relation_cache(path, work)
    _, _, _, candidates, _ = load_paper(path, markdown_root)
    if not destination.exists():
        texts = [relation_query(candidate) for candidate in candidates]
        vectors = EMBEDDER.encode(texts, query=True)
        temporary = destination.with_suffix('.tmp.npz')
        np.savez(temporary, keys=np.asarray([embedding_key(text, True) for text in texts]), vectors=vectors)
        temporary.replace(destination)
        EMBEDDER.cache.clear()
    return len(candidates)


def prepare_embeddings(job):
    path, markdown_root, work = job
    destination = cache_file(path, work)
    markdown_path, _, _, candidates, _ = load_paper(path, markdown_root)
    markdown = markdown_path.read_bytes().decode('utf-8')
    digest = sha256(markdown.encode()).hexdigest()
    if destination.exists():
        with np.load(destination, allow_pickle=False) as archive:
            if str(archive['markdown_sha256']) == digest:
                return len(candidates)
    index = CompactEvidenceIndex(markdown, EMBEDDER)
    phrases = [u.text[a:b] for u in index.units for a, b in sentence_ranges(u.text)]
    dense_queries = []
    for c in candidates:
        source, target = endpoint_names(c)
        endpoints = {'source': source, 'target': target}
        for _, text, side in index.facets_for(c):
            suffix = (f' Indicators: {source} and {target}' if side == 'both'
                      else f' Indicator: {endpoints[side]}' if side else '')
            dense_queries.append(text + suffix)
    vectors = EMBEDDER.encode(phrases)
    passage_keys = [embedding_key(text, False) for text in phrases]
    queries = EMBEDDER.encode(dense_queries)
    query_keys = [embedding_key(text, True) for text in dense_queries]
    cache = dict(zip(passage_keys + query_keys, np.concatenate((vectors, queries)), strict=True))
    EMBEDDER.cache.clear()
    temporary = destination.with_suffix('.tmp.npz')
    np.savez(temporary, markdown_sha256=digest, keys=np.asarray(list(cache)), vectors=np.stack(list(cache.values())))
    temporary.replace(destination)
    return len(candidates)


def evaluate_paper(path, markdown_root, cache_root):
    markdown_path, positions, references, candidates, methods = load_paper(
        path, markdown_root, with_methods=True)
    markdown = markdown_path.read_bytes().decode('utf-8')
    embedder = CachedBGE(cache_file(path, cache_root), [relation_cache(path, cache_root)])
    if sha256(markdown.encode()).hexdigest() != embedder.markdown_sha256:
        raise ValueError(f'Inconsistent BGE cache: {markdown_path}')
    index = CompactEvidenceIndex(markdown, embedder)
    rows = []
    for i, (position, candidate, chains) in enumerate(zip(positions, candidates, references, strict=True)):
        units = index.rank(candidate, retrieval_query(candidate), limit=TOP_K)
        scores = {method: score(chains, values[i]) for method, values in methods.items()}
        scores['0'] = score(chains, [unit.text for _, unit in units])
        rows.append([position + 1, candidate['relation'], scores])
        index.features.clear()
    return str(path), rows


def summarize(records):
    metrics = defaultdict(lambda: defaultdict(Counter))
    for _, rows in records:
        for _, relation, methods in rows:
            for key, (passed, matched, annotated) in methods.items():
                for label in ('overall', relation):
                    metrics[key][label].update(relations=1, passed=passed, matched=matched,
                                               annotated=annotated, recall_sum=matched / annotated)
    return {method: {label: dict(result, pass_rate=result['passed'] / result['relations'],
                                 recall=result['recall_sum'] / result['relations'])
                     for label, result in rows.items()} for method, rows in metrics.items()}


def files(root):
    papers = sorted(root.glob('*/*/final.json'))
    if not papers:
        raise ValueError(f'No paper reference files under {root}')
    return papers
