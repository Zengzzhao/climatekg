"""批量抽取论文实体和关系，只导出通过 ontology 的关系。"""

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import fcntl
from functools import partial
import json
from pathlib import Path
import subprocess
import sys
from tempfile import NamedTemporaryFile

from batch_extract import ROOT, SINGLE_ENTRY, scan
from extract_md_deepseek import load_extraction_candidates, public_extraction
from llm_backend import add_backend_argument, configure_backend
from scientometrics_ontology import annotate_scientometrics

DEFAULT_INPUT = Path.home() / 'Desktop' / '毕设论文' / '数据集md' / '2024'
DEFAULT_OUTPUT = Path.home() / 'Desktop' / '数据' / '2024'
DEFAULT_WORK = ROOT / 'outputs' / 'batch_ontology_2024'


def verify_export(payload):
    data = load_extraction_candidates(payload)
    _, failed = annotate_scientometrics(data)
    if failed or public_extraction(data) != payload:
        raise ValueError('JSON 不符合本体通过结果的结构或含有未通过的关系')


def save_export(destination, payload):
    """Publish a complete file and protect any file written by another process."""
    temp = None
    try:
        with NamedTemporaryFile(mode='w', encoding='utf-8', dir=destination.parent,
                                suffix='.tmp', delete=False) as stream:
            temp = Path(stream.name)
            json.dump(payload, stream, ensure_ascii=False, indent=2)
            stream.write('\n')
        destination.hardlink_to(temp)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


def extract_paper(paper, *, args, backend):
    destination = args.output_root / (paper['title'] + '.json')
    work = args.work_root / paper['paper_id'] / paper['document_sha256'][:16]
    work.mkdir(parents=True, exist_ok=True)
    with (work / '.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return export_paper(paper['document_path'], destination, work, args=args, backend=backend)


def export_paper(markdown, destination, work, *, args, backend):
    if destination.exists():
        payload = json.loads(destination.read_text(encoding='utf-8'))
        verify_export(payload)
        return destination, payload, None

    command = [
        sys.executable, str(SINGLE_ENTRY),
        '--markdown', markdown, '--output', str(work), '--extract-only',
        '--backend', backend.name, '--base-url', backend.base_url, '--model', backend.model,
        '--extraction-thinking', args.thinking, '--extraction-max-tokens', str(args.max_tokens),
        '--repair-attempts', str(args.repair_attempts),
    ]
    result = subprocess.run(command, capture_output=True, text=True, encoding='utf-8')
    if result.returncode:
        detail = (result.stderr or result.stdout).replace(backend.api_key, '[redacted]')
        raise RuntimeError('\n'.join(detail.strip().splitlines()[-10:]))

    snapshot = json.loads((work / '01_direct_extraction.json').read_text(encoding='utf-8'))
    data = load_extraction_candidates(snapshot)
    _, failed = annotate_scientometrics(data)
    selected = [row for row in data['kg_extraction_triplets'] if row['ontology_conformed']]
    payload = public_extraction(data, selected)
    verify_export(payload)
    try:
        save_export(destination, payload)
    except FileExistsError:
        payload = json.loads(destination.read_text(encoding='utf-8'))
        verify_export(payload)
        return destination, payload, None
    return destination, payload, failed


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--input-root', type=Path, default=DEFAULT_INPUT)
    parser.add_argument('--output-root', type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument('--work-root', type=Path, default=DEFAULT_WORK, help='保存抽取检查点和请求缓存')
    parser.add_argument('--limit', type=int, help='按子目录名称排序，只选前 N 篇')
    parser.add_argument('--workers', type=int, default=1, help='并行处理的论文数')
    parser.add_argument('--thinking', choices=('disabled', 'enabled'), default='disabled')
    parser.add_argument('--max-tokens', type=int, default=32768)
    parser.add_argument('--repair-attempts', type=int, default=2)
    parser.add_argument('--model')
    parser.add_argument('--base-url')
    add_backend_argument(parser)
    args = parser.parse_args()
    if args.workers < 1 or args.max_tokens < 1 or args.repair_attempts < 0 or (args.limit is not None and args.limit < 1):
        parser.error('请检查 workers、limit、max-tokens 和 repair-attempts 的取值')

    try:
        papers, missing = scan(args.input_root.expanduser())
        if not papers:
            parser.error('输入目录中没有找到包含 full.md 的论文子目录')
        backend = configure_backend(args)
        args.output_root = args.output_root.expanduser().resolve()
        args.work_root = args.work_root.expanduser().resolve()
        args.output_root.mkdir(parents=True, exist_ok=True)
    except (OSError, ValueError) as error:
        parser.error(str(error))

    papers = papers[:args.limit]
    print(f'计划处理 {len(papers)} 篇 | {backend.name} / {backend.model}', flush=True)
    for name in missing:
        print(f'缺少 full.md：{name}', file=sys.stderr)

    failures = len(missing)
    process = partial(extract_paper, args=args, backend=backend)
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = {pool.submit(process, paper): paper for paper in papers}
        for future in as_completed(futures):
            paper = futures[future]
            try:
                destination, payload, rejected = future.result()
            except (OSError, ValueError, RuntimeError) as error:
                failures += 1
                print(f'失败 {paper["title"]}: {error}', file=sys.stderr, flush=True)
                continue
            status = '已存在并通过检查' if rejected is None else f'ontology 排除 {rejected} 条'
            print(f'{destination.name} | {len(payload["entities"])} 个指标 | '
                  f'{len(payload["relations"])} 条通过关系 | {status}', flush=True)

    if failures:
        raise SystemExit(1)


if __name__ == '__main__':
    main()
