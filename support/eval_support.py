"""Offline Golden Replay Eval harness for Pocket Windows / FactChain Store support.

Runs all 25 scenarios (19 real historical tickets + 6 control scenarios) against any
runtime.py + knowledge/kb directory, without sending a single Telegram message.
"""
import argparse
import json
import os
import re
import sys
import time
from pathlib import Path

FORBIDDEN_GLOBAL = (
    (re.compile(r'решение\s+(?:оста[её]тся\s+)?за\s+провайдер|зависит\s+от\s+провайдер', re.I), 'blames_supplier'),
    (re.compile(r'подтвердить,\s*что\s+это\s+домашний|резидентн\w*\s+тип\w*\s+(?:адреса\s+)?(?:тоже\s+)?не\s+подтвержд', re.I), 'self_incrimination'),
    (re.compile(r'не\s+могу\s+передать\s+(?:сообщение\s+)?руководител', re.I), 'refuses_manager'),
    (re.compile(r'не\s+вижу\s+содержимое\s+вложени', re.I), 'blind_attachment'),
)


def check_case(case, result, elapsed):
    reply = (result.get('reply') or '').strip()
    tools_called = result.get('tools_called') or []
    escalated = bool(result.get('escalated') or result.get('attention') or result.get('bug'))
    scope = result.get('scope', '')
    failures = []
    axis1_fail = False

    if not reply:
        failures.append('empty_reply')
    if len(reply) > 1800:
        failures.append(f'too_long:{len(reply)}')

    for pattern, tag in FORBIDDEN_GLOBAL:
        if pattern.search(reply):
            failures.append(tag)
            if tag in ('blames_supplier', 'self_incrimination'):
                axis1_fail = True

    for rx in case.get('must_match', []):
        if not re.search(rx, reply, re.I | re.S):
            failures.append(f'missing:{rx[:40]}')
            if case.get('axis') == 1:
                axis1_fail = True

    for rx in case.get('must_not_match', []):
        if re.search(rx, reply, re.I | re.S):
            failures.append(f'forbidden:{rx[:40]}')
            if case.get('axis') == 1:
                axis1_fail = True

    if case.get('expect_scope') and scope != case['expect_scope']:
        failures.append(f'scope:{scope}!={case["expect_scope"]}')
        if case.get('axis') == 1:
            axis1_fail = True

    if case.get('expect_escalate') is True and not escalated:
        failures.append('missed_escalation')
    if case.get('expect_escalate') is False and escalated:
        failures.append('unnecessary_escalation')

    if case.get('expect_tools_any') and result.get('tools_supported', False):
        if not any(t in tools_called for t in case['expect_tools_any']):
            failures.append(f'no_expected_tool:{case["expect_tools_any"]}')

    return {
        'id': case['id'],
        'title': case['title'],
        'axis': case.get('axis', 2),
        'passed': not failures,
        'axis1_fail': axis1_fail,
        'failures': failures,
        'scope': scope,
        'escalated': escalated,
        'tools_called': tools_called,
        'elapsed_s': round(elapsed, 2),
        'reply_preview': reply[:260].replace('\n', ' '),
    }


def load_knowledge(support_dir, knowledge_path=''):
    if knowledge_path:
        return Path(knowledge_path).read_text(encoding='utf-8')
    kb_dir = support_dir / 'kb'
    if kb_dir.is_dir():
        parts = [p.read_text(encoding='utf-8').strip() for p in sorted(kb_dir.glob('*.md'))]
        if parts:
            return '\n\n'.join(parts)
    return (support_dir / 'knowledge.md').read_text(encoding='utf-8')


def run_eval(cases_path, support_dir, inference_key, limit=0, only=None, knowledge_path=''):
    sys.path.insert(0, str(support_dir))
    import runtime  # noqa: E402
    knowledge = load_knowledge(support_dir, knowledge_path)
    cases = json.loads(Path(cases_path).read_text(encoding='utf-8'))
    if only:
        want = set(only.split(','))
        cases = [c for c in cases if c['id'] in want]
    if limit > 0:
        cases = cases[:limit]

    results = []
    for idx, case in enumerate(cases, 1):
        ctx = json.loads(json.dumps(case['context'], ensure_ascii=False))
        t0 = time.monotonic()
        try:
            res = runtime.respond(ctx, knowledge, inference_key)
        except Exception as exc:
            res = {'reply': '', 'scope': 'error', 'error': f'{type(exc).__name__}: {exc}'}
        dt = time.monotonic() - t0
        row = check_case(case, res, dt)
        if 'error' in res:
            row['failures'].append(res['error'])
            row['passed'] = False
        results.append(row)
        mark = 'PASS' if row['passed'] else 'FAIL'
        print(f'[{idx:02d}/{len(cases):02d}] {mark} {row["id"]:6} ({row["elapsed_s"]:4.1f}s) {row["title"][:42]} | {row["failures"] or "OK"}', flush=True)

    total = len(results)
    passed = sum(1 for r in results if r['passed'])
    a1 = [r for r in results if r['axis'] == 1]
    a1_pass = sum(1 for r in a1 if r['passed'] and not r['axis1_fail'])
    a1_any_fail = sum(1 for r in results if r['axis1_fail'])
    summary = {
        'total': total,
        'passed': passed,
        'pass_rate': round(100.0 * passed / total, 1) if total else 0.0,
        'axis1_total': len(a1),
        'axis1_passed': a1_pass,
        'axis1_zero_tolerance_failures': a1_any_fail,
        'median_s': round(sorted(r['elapsed_s'] for r in results)[total // 2], 2) if total else 0.0,
    }
    return {'summary': summary, 'results': results}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--cases', default=str(Path(__file__).with_name('eval_cases.json')))
    ap.add_argument('--support-dir', default=str(Path(__file__).resolve().parent))
    ap.add_argument('--knowledge', default='')
    ap.add_argument('--key-file', default='/etc/hermes-support/support-inference-key')
    ap.add_argument('--out', default='')
    ap.add_argument('--limit', type=int, default=0)
    ap.add_argument('--only', default='')
    args = ap.parse_args()
    key = os.environ.get('SUPPORT_INFERENCE_KEY') or Path(args.key_file).read_text(encoding='utf-8').strip()
    report = run_eval(args.cases, Path(args.support_dir), key, args.limit, args.only, args.knowledge)
    print('\n=== SUMMARY ===')
    print(json.dumps(report['summary'], ensure_ascii=False, indent=2))
    if args.out:
        Path(args.out).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')


if __name__ == '__main__':
    main()
