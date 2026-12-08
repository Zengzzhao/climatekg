"""Schedule independent Codex reviews over prepared papers and resume unfinished subsets."""
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
import json
from time import sleep

from codex_review_runner import CodexReviewRunner, compact_review_papers
from reviewed_evidence_batch import ROOT, apply_review, completion, reviewer_input


MAX_RELATIONS = 8
MAX_REVIEW_INPUT_CHARS = 80000
MAX_ROUNDS_WITHOUT_COMPLETION = 8


def batches(context, indices=None):
    candidates = reviewer_input(context, 1)['relations']
    group, size = set(), 0
    for row in candidates:
        index = row['relation_index']
        if indices is not None and index not in indices:
            continue
        compact, = compact_review_papers([dict(relations=[row])])
        length = len(json.dumps(compact, ensure_ascii=False, separators=(',', ':')))
        if group and (len(group) == MAX_RELATIONS or size + length > MAX_REVIEW_INPUT_CHARS):
            yield group, size
            group, size = set(), 0
        group.add(index)
        size += length
    if group:
        yield group, size


def pending_request(context, indices, position):
    request = reviewer_input(context, position)
    request['relations'] = [
        row for row in request['relations'] if row['relation_index'] in indices
    ]
    return request


def review_group(tasks, backend):
    runner = CodexReviewRunner(ROOT.parent)
    errors = {}
    for review_round in range(1, MAX_ROUNDS_WITHOUT_COMPLETION + 1):
        active = []
        for context, indices in tasks:
            request = pending_request(context, indices, review_round)
            if request['relations']:
                if context[2]['paper_id'] in errors:
                    request['previous_protocol_error'] = errors[context[2]['paper_id']]
                active.append((context, indices, request))
            else:
                apply_review(context, dict(paper_id=request['paper_id'], relations=[]),
                             'Codex review completed for all requested candidates', backend, review_round, indices)
        if not active:
            return {}
        try:
            result = runner.review([request for _, _, request in active])
            papers = {paper['paper_id']: paper for paper in result['papers']}
            if len(result['papers']) != len(papers) or papers.keys() != {
                    request['paper_id'] for _, _, request in active}:
                raise ValueError('Codex review did not cover exactly the requested papers')
        except Exception as error:
            if len(active) > 1:
                failures = {}
                for context, indices, _ in active:
                    failures.update(review_group([(context, indices)], backend))
                return failures
            for _, _, request in active:
                errors[request['paper_id']] = f'{type(error).__name__}: {error}'[:1600]
            print(f'Codex 复核重试第 {review_round} 轮 | {list(errors.values())}', flush=True)
            continue
        source = f'{result["review_source"]} (session {result["thread_id"]})'
        for context, indices, request in active:
            paper_id = request['paper_id']
            try:
                applied = apply_review(context, papers[paper_id], source, backend, review_round, indices,
                                       usage=result.get('usage'))
                pending = pending_request(context, indices, review_round)
                if applied or not pending['relations']:
                    errors.pop(paper_id, None)
                    print(f'复核完成 {context[4].name} | {len(indices)} 条候选', flush=True)
            except Exception as error:
                errors[paper_id] = f'{type(error).__name__}: {error}'[:1600]
                print(f'复核结果需补正 {context[4].name}: {errors[paper_id]}', flush=True)
    return {
        context[2]['paper_id']: dict(
            file=context[4].name, relations=[row['relation_index'] for row in request['relations']],
            error=errors.get(context[2]['paper_id'], 'Codex/Validator 补查未结束'))
        for context, indices in tasks
        if (request := pending_request(context, indices, MAX_ROUNDS_WITHOUT_COMPLETION))['relations']
    }


def review_all(contexts, backend, workers, watch_preparation=False):
    outstanding = [context for context in contexts if not completion(context)]
    available = []
    failures = {}
    with ThreadPoolExecutor(max_workers=workers) as pool:
        jobs = set()
        while outstanding or available or jobs:
            unpublished = []
            for context in outstanding:
                work = context[3]
                if (work / 'prepared.json').is_file():
                    groups = list(batches(context))
                    if groups:
                        available.extend((context, indices, size) for indices, size in groups)
                    else:
                        apply_review(context, dict(paper_id=context[2]['paper_id'], relations=[]),
                                     'No candidates or all candidates previously reviewed', backend, 1)
                else:
                    unpublished.append(context)
            outstanding = unpublished
            if outstanding and (not watch_preparation or
                    (outstanding[0][3].parents[2] / 'prepare_failures.json').exists()):
                for context in outstanding:
                    failures[context[2]['paper_id']] = dict(file=context[4].name, error='Evidence preparation incomplete')
                outstanding = []
            while available and len(jobs) < workers:
                first, indices, total = available.pop(0)
                tasks = [(first, indices)]
                count = len(indices)
                occupied = {first[2]['paper_id']}
                for other in available[:]:
                    context, indices, size = other
                    key = context[2]['paper_id']
                    if (len(tasks) < 3 and key not in occupied and count + len(indices) <= MAX_RELATIONS
                            and total + size <= MAX_REVIEW_INPUT_CHARS):
                        tasks.append((context, indices))
                        occupied.add(key)
                        count += len(indices)
                        total += size
                        available.remove(other)
                jobs.add(pool.submit(review_group, tasks, backend))
            if jobs:
                done, jobs = wait(jobs, timeout=10, return_when=FIRST_COMPLETED)
                for job in done:
                    failures.update(job.result())
            elif outstanding:
                sleep(10)
    return failures
