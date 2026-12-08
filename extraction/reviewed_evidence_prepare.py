"""Stage six-method retrieval and pool Validator judgments for Codex review."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from uuid import uuid4

from compare_evidence_methods import (
    ASSEMBLY_PROMPT,
    METHODS,
    RequestCache,
    Reranker,
    TOP_K,
    digest,
    evidence_pool,
    locate,
    publication_payload,
    read_json,
    request_chains,
    retrieved_evidence,
    verify_span,
)
from compact_evidence import CompactEvidenceIndex, bge_path, retrieval_metadata
from evidence_retrieval import FrozenBGE
from experiments.migrated_baseline.evidence_agent import extract_evidence
from experiments.migrated_baseline.run import save
from extract_md_deepseek import load_extraction_candidates, public_relation
from llm_backend import openai_client
from validation_agent import validate_relation_conditions


class ReviewedRequestCache(RequestCache):
    """Retry malformed model output with the parser's protocol feedback."""

    def cached_request(self, **request):
        correction = getattr(self.current, 'correction', None)
        if correction:
            messages = [dict(message) for message in request['messages']]
            messages[0]['content'] += (
                '\n上一次响应未能解析。请重新按原任务判断，遵守原输出格式。'
                '此提示只修正响应结构，不代表候选关系成立或不成立。'
                f'解析错误：{correction}。'
                'Validator 的 supported 检查必须列出当前请求中实际存在的证据 ID，'
                '只有原规则允许基于预审资格判断 scope 时可使用空数组。'
            )
            request['messages'] = messages
        return super().cached_request(**request)

    def run(self, operation):
        self.current.correction = None
        try:
            for attempt in range(5):
                self.current.last = None
                try:
                    return operation()
                except (ValueError, KeyError, TypeError, IndexError, AttributeError) as error:
                    path = self.current.last
                    if attempt == 4 or path is None or not path.is_file():
                        raise
                    rejected = self.directory / 'malformed_responses'
                    rejected.mkdir(parents=True, exist_ok=True)
                    path.replace(rejected / f'{path.stem}-{uuid4().hex}.json')
                    self.current.correction = f'{attempt + 1}. {type(error).__name__}: {str(error)[:450]}'
        finally:
            self.current.correction = None


def local_evidence(work, triples, markdown, models, model_lock):
    path = work / 'local_retrieval.json'
    if path.is_file() and (work / 'units.json').is_file():
        rows = read_json(path)
        if len(rows) == len(triples):
            return rows

    if triples:
        with model_lock:
            if not models:
                models.extend((FrozenBGE(bge_path()), Reranker()))
            embedder, reranker = models
            try:
                index = CompactEvidenceIndex(markdown, embedder)
                rows = retrieved_evidence(triples, markdown, embedder, index, reranker)
            finally:
                embedder.cache.clear()
    else:
        index = CompactEvidenceIndex(markdown, None)
        rows = []

    save(work / 'units.json', [asdict(unit) for unit in index.units])
    save(work / 'retrieval_config.json', retrieval_metadata(index))
    save(path, rows)
    return rows


def llm_evidence(triple, markdown, client, model, cache, checkpoint):
    if checkpoint.is_file():
        return read_json(checkpoint)['fragments']

    quotes = cache.run(lambda: extract_evidence(client, model, markdown, triple, 16384, 'disabled'))
    spans = [locate(quote, markdown) for quote in quotes]
    fragments = list({(span['start'], span['end']): span for span in spans if span}.values())
    save(checkpoint, dict(
        request=cache.current.last.stem,
        fragments=fragments,
        unlocated=[quote for quote, span in zip(quotes, spans, strict=True) if span is None],
    ))
    return fragments


def validate_pool(triple, method_outputs, client, model, cache, checkpoint, position):
    pool = evidence_pool(method_outputs)
    candidate = public_relation(triple)
    del candidate['evidence']
    state = read_json(checkpoint) if checkpoint.is_file() else dict(
        relation_index=position, candidate=candidate, pool=list(pool.values()), attempts=[],
        fulltext_rounds=[], complete=False,
    )
    if state['complete']:
        return

    def propose():
        chains = request_chains(client, model, candidate, ASSEMBLY_PROMPT, dict(
            excerpts=[{key: unit[key] for key in ('id', 'text', 'start', 'end')} for unit in pool.values()],
        ))
        if any(unit not in pool for chain in chains for unit in chain):
            raise ValueError('Evidence chain used an ID outside the pool')
        return chains

    attempts = state['attempts']
    seen = {frozenset(' '.join(text.split()) for text in item['evidence']) for item in attempts}
    proposals = cache.run(propose) if pool else []
    for proposal in proposals:
        unique = {' '.join(pool[unit]['text'].split()): pool[unit] for unit in proposal}
        key = frozenset(unique)
        if key in seen:
            continue
        fragments = sorted(unique.values(), key=lambda span: (span['start'], span['end']))
        evidence = [span['text'] for span in fragments]
        result = cache.run(lambda: validate_relation_conditions(
            client, model, dict(triple, evidence=evidence)))
        attempts.append(dict(origin='pool', fragments=fragments, evidence=evidence,
                             validator_request=cache.current.last.stem, **result))
        seen.add(key)
        save(checkpoint, state)

    state['complete'] = True
    save(checkpoint, state)


def save_method_exports(payload, extracts, work):
    save(work / 'extractions.json', extracts)
    for method in METHODS:
        rows = [[span['text'] for span in extracts_row[method]] for extracts_row in extracts]
        save(work / 'exports' / f'{method}.json', publication_payload(payload, rows))


def retrieval_files(work):
    return [work / 'units.json', work / 'extractions.json',
            *(work / 'exports' / f'{method}.json' for method in METHODS)]


def verify_method_exports(context):
    payload, markdown, _, work, _, _ = context
    extracts = read_json(work / 'extractions.json')
    units = {span['id']: span for span in read_json(work / 'units.json')}
    for method in METHODS:
        method_evidence = []
        for row in extracts:
            spans = row[method]
            if method != 'llm' and (len(spans) != min(TOP_K, len(units))
                    or len({span['id'] for span in spans}) != len(spans)
                    or any(units.get(span['id']) != span for span in spans)):
                raise ValueError(f'{method} is missing shared Top-12 units')
            for span in spans:
                verify_span(span, markdown)
            method_evidence.append([span['text'] for span in spans])
        if read_json(work / 'exports' / f'{method}.json') != publication_payload(payload, method_evidence):
            raise ValueError(f'{method} output does not match source candidates and original evidence')
    return extracts


def read_retrieval(context):
    _, _, identity, work, destination, _ = context
    marker = work / 'retrieved.json'
    if not marker.is_file():
        raise FileNotFoundError(f'{destination.name}: missing retrieval receipt; run retrieve first')
    receipt = read_json(marker)
    files = retrieval_files(work)
    if receipt['identity'] != identity or receipt['sha256'] != {
        str(path.relative_to(work)): digest(path) for path in files
    }:
        raise ValueError(f'{destination.name}: retrieval files do not match their recorded fingerprints')
    return verify_method_exports(context)


def retrieve_paper(context, backend, workers, models, model_lock):
    """Write only six evidence exports and their original source offsets."""
    payload, markdown, identity, work, _, _ = context
    marker = work / 'retrieved.json'
    if marker.is_file():
        return read_retrieval(context)

    save(work / 'inputs.json', identity)
    files = retrieval_files(work)
    if not all(path.is_file() for path in files):
        triples = load_extraction_candidates(payload)['kg_extraction_triplets']
        method_results = local_evidence(work, triples, markdown, models, model_lock)
        extracts = []
        if triples:
            with openai_client(api_key=backend.api_key, base_url=backend.base_url,
                               timeout=180, max_retries=2) as client, \
                    ThreadPoolExecutor(max_workers=workers) as executor:
                cache = ReviewedRequestCache(client, work)

                def model_evidence(indexed):
                    position, triple = indexed
                    excerpts = llm_evidence(triple, markdown, client, backend.model, cache,
                                            work / 'llm_excerpts' / f'{position + 1:03}.json')
                    return dict(llm=excerpts, **method_results[position])

                extracts = list(executor.map(model_evidence, enumerate(triples)))
        save_method_exports(payload, extracts, work)

    extracts = verify_method_exports(context)
    save(marker, dict(identity=identity,
                      sha256={str(path.relative_to(work)): digest(path) for path in files}))
    return extracts


def prepare_paper(context, backend, workers, models, model_lock):
    """Assemble and validate pool chains without publishing final.json."""
    payload, _, identity, work, _, _ = context
    marker = work / 'prepared.json'
    if marker.is_file():
        prepared = read_json(marker)
        if prepared != dict(identity=identity, candidate_count=len(payload['relations'])):
            raise ValueError(f'Preparation marker disagrees with source: {marker}')
        return prepared

    extracts = retrieve_paper(context, backend, workers, models, model_lock)
    triples = load_extraction_candidates(payload)['kg_extraction_triplets']
    if triples:
        with openai_client(api_key=backend.api_key, base_url=backend.base_url,
                           timeout=180, max_retries=2) as client, \
                ThreadPoolExecutor(max_workers=workers) as executor:
            cache = ReviewedRequestCache(client, work)

            def validate(indexed):
                position, triple = indexed
                validate_pool(triple, extracts[position], client, backend.model, cache,
                              work / 'chain_checks' / f'{position + 1:03}.json', position + 1)

            list(executor.map(validate, enumerate(triples)))

    prepared = dict(identity=identity, candidate_count=len(triples))
    save(marker, prepared)
    return prepared
