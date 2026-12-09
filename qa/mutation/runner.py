"""Business defect detection audit using existing offline QA profiles."""

from argparse import ArgumentParser
from collections import Counter
import difflib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import signal
import subprocess
import sys
from tempfile import TemporaryDirectory

from scripts.candidate_identity import compute_candidate_identity, sha256_file


ROOT = Path(__file__).resolve().parents[2]
CATALOG = Path(__file__).with_name('catalog.json')
PROFILES = ('ReleaseGate', 'FullMarket10D', 'FullOffline', 'DesktopE2E')
IDENTIFIER = re.compile(r'[A-Za-z0-9][A-Za-z0-9_-]{0,79}')
ASSERTION = re.compile(r'\b(?:AssertionError|OracleViolation|INV-\d{3})\b')
ENV_KEYS = {'PATH', 'PATHEXT', 'SYSTEMROOT', 'WINDIR', 'COMSPEC', 'SYSTEMDRIVE', 'LANG',
            'LC_ALL', 'NUMBER_OF_PROCESSORS', 'PROCESSOR_ARCHITECTURE', 'OS'}


class InvalidMutation(ValueError):
    """A mutation cannot be applied unambiguously to this candidate."""


def write_json(path, payload):
    temp = path.with_suffix('.tmp')
    temp.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')
    temp.replace(path)


def read_json(path):
    return json.loads(path.read_text(encoding='utf-8-sig'))


def git(workdir, env, *args):
    return subprocess.check_output(['git', *args], cwd=workdir, env=env, encoding='utf-8', timeout=90).strip()


def validate_catalog():
    catalog = read_json(CATALOG)
    if catalog['version'] != 1:
        raise ValueError('Unsupported mutation catalog version')
    defects = {}
    for item in catalog['defects']:
        key = item['id']
        path = PurePosixPath(item['path'])
        if (not IDENTIFIER.fullmatch(key) or key in defects or path.parts[:2] != ('src', 'online_trader')
                or '..' in path.parts or path.suffix != '.py' or '\\' in item['path']):
            raise ValueError('Invalid mutation identifier or production source path')
        if not item['before'] or item['before'] == item['after'] or not item['defect'] or not item['contract']:
            raise ValueError(f'{key}: mutation and business contract are required')
        defects[key] = item
    return defects


def apply_mutation(checkout, item, evidence):
    path = (checkout / item['path']).resolve()
    if not path.is_relative_to(checkout / 'src' / 'online_trader') or not path.is_file():
        raise InvalidMutation('Target missing or outside production source in the audit copy')
    old = path.read_text(encoding='utf-8')
    matches = old.count(item['before'])
    if matches != 1:
        raise InvalidMutation(f'Expected one exact anchor, found {matches}')
    new = old.replace(item['before'], item['after'], 1)
    try:
        compile(new, item['path'], 'exec')
    except SyntaxError as error:
        raise InvalidMutation(f'Mutated source cannot compile: {error}') from error
    patch = ''.join(difflib.unified_diff(old.splitlines(True), new.splitlines(True),
                                         fromfile='a/' + item['path'], tofile='b/' + item['path']))
    (evidence / 'mutation.diff').write_text(patch, encoding='utf-8')
    path.write_text(new, encoding='utf-8', newline='\n')


def isolation_env(sandbox, checkout):
    env = {key: value for key, value in os.environ.items() if key.upper() in ENV_KEYS}
    for name in ('temp', 'profile', 'guard'):
        (sandbox / name).mkdir()
    profile = str(sandbox / 'profile')
    guard = sandbox / 'guard'
    shutil.copyfile(Path(__file__).with_name('loopback_guard.py'), guard / 'sitecustomize.py')
    env.update({
        'HOME': profile, 'USERPROFILE': profile, 'APPDATA': profile, 'LOCALAPPDATA': profile,
        'TMP': str(sandbox / 'temp'), 'TEMP': str(sandbox / 'temp'), 'TMPDIR': str(sandbox / 'temp'),
        'GIT_CONFIG_NOSYSTEM': '1', 'GIT_CONFIG_GLOBAL': os.devnull,
        'GIT_TERMINAL_PROMPT': '0', 'GIT_ALLOW_PROTOCOL': 'file',
        'PYTHONNOUSERSITE': '1', 'PYTHONDONTWRITEBYTECODE': '1', 'PYTHONHASHSEED': '0',
        'PYTHONPATH': os.pathsep.join(str(path) for path in (guard, checkout / 'src', checkout)),
        'QT_QPA_PLATFORM': 'offscreen',
    })
    return env


def run_profile(checkout, env, profile, evidence, identity, timeout):
    evidence.mkdir()
    output = checkout / 'output' / 'tests'
    previous = set(output.glob('*/test-results.json'))
    process_group = {'creationflags': subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == 'nt' else {
        'start_new_session': True,
    }
    with (evidence / 'runner.log').open('wb') as log:
        with subprocess.Popen(
            [sys.executable, '-X', 'utf8', 'qa/test_runner.py', '--profile', profile],
            cwd=checkout, env=env, stdout=log, stderr=subprocess.STDOUT, **process_group,
        ) as child:
            try:
                code = child.wait(timeout=timeout)
            except (subprocess.TimeoutExpired, KeyboardInterrupt) as error:
                if os.name == 'nt':
                    subprocess.run(['taskkill.exe', '/PID', str(child.pid), '/T', '/F'],
                                   env=env, stdout=log, stderr=subprocess.STDOUT, timeout=30, check=False)
                else:
                    os.killpg(child.pid, signal.SIGKILL)
                if child.poll() is None:
                    child.kill()
                child.wait(timeout=30)
                if isinstance(error, KeyboardInterrupt):
                    raise
                return {'status': 'ERROR', 'reason': 'profile timeout'}
    produced = set(output.glob('*/test-results.json')) - previous
    if len(produced) != 1:
        return {'status': 'ERROR', 'reason': f'expected one test-results.json, got {len(produced)} (exit {code})'}
    path, = produced
    shutil.copyfile(path, evidence / path.name)
    data = read_json(path)
    if (data['profile'] != profile or data['candidate_commit'] != identity['head']
            or data['candidate_tree_sha256'] != identity['tree_sha256']
            or data.get('candidate_changed_during_run') is not False):
        return {'status': 'ERROR', 'reason': 'profile evidence refers to a different or changing checkout'}
    rows = [row for key in ('cases', 'scenarios', 'unittest_cases', 'e2e_scenarios') for row in data.get(key, ())]
    if not rows or len({row['test_id'] for row in rows}) != len(rows):
        return {'status': 'ERROR', 'reason': 'empty or ambiguous profile coverage'}
    for index, row in enumerate(rows):
        if not row.get('report_path'):
            continue
        report_path = Path(row['report_path']).resolve()
        if report_path.is_relative_to(path.parent.resolve()) and report_path.is_file():
            if row['status'] != 'PASS':
                shutil.copyfile(report_path, evidence / f'scenario-{index}.json')
            business_cases = read_json(report_path).get('cases', [])
            for business_case in business_cases:
                if business_case['status'] not in {'PASS', 'SKIP'} and not ASSERTION.search(
                    business_case.get('error', '')
                ):
                    return {'status': 'ERROR', 'reason': f"{row['test_id']} contains an unclassified case failure"}
    try:
        environment_path = path.parent / 'environment.json'
        shutil.copyfile(environment_path, evidence / environment_path.name)
    except FileNotFoundError:
        return {'status': 'ERROR', 'reason': 'missing profile environment evidence'}
    return {
        'status': 'COMPLETED', 'exit_code': code,
        'manifest_sha256': data.get('manifest_sha256'), 'test_asset_sha256': data.get('test_asset_sha256'),
        'rows': {row['test_id']: row['status'] for row in rows},
        'assertions': [row['test_id'] for row in rows
                       if row['status'] == 'FAIL' and ASSERTION.search(row.get('detail') or '')],
        'sha256': sha256_file(path),
    }


def execute_copy(scratch_parent, evidence, sha, profiles, timeout, item=None):
    evidence.mkdir()
    with TemporaryDirectory(prefix='checkout-', dir=scratch_parent) as scratch:
        sandbox = Path(scratch).resolve()
        if not sandbox.is_relative_to(scratch_parent):
            raise ValueError('Scratch directory escaped the audit run')
        checkout = sandbox / 'repo'
        env = isolation_env(sandbox, checkout)
        git(sandbox, env, 'clone', '--local', '--shared', '--no-checkout', '--', str(ROOT), str(checkout))
        git(checkout, env, 'remote', 'remove', 'origin')
        git(checkout, env, '-c', 'core.longpaths=true', '-c', 'core.hooksPath=' + os.devnull,
            'checkout', '--detach', sha)
        if item:
            apply_mutation(checkout, item, evidence)
        identity = compute_candidate_identity(checkout, include_entries=False)
        results = {profile: run_profile(checkout, env, profile, evidence / profile, identity, timeout)
                   for profile in profiles}
    return {'identity': identity, 'profiles': results}


def compare(baseline, observed):
    if observed['status'] != 'COMPLETED':
        return {'status': 'ERROR', 'reason': observed['reason']}
    if baseline['rows'].keys() != observed['rows'].keys() or any(
        baseline[key] != observed[key] for key in ('manifest_sha256', 'test_asset_sha256')
    ):
        return {'status': 'ERROR', 'reason': 'test selection or assets differ from baseline'}
    regressions = {case: status for case, status in observed['rows'].items() if status != baseline['rows'][case]}
    if observed['exit_code'] == 0 and not regressions:
        return {'status': 'SURVIVED'}
    assertions = [case for case in observed['assertions'] if regressions.get(case) == 'FAIL']
    if (observed['exit_code'] == 1 and assertions and set(regressions.values()) == {'FAIL'}
            and set(assertions) == set(regressions)):
        return {'status': 'DETECTED', 'assertions': assertions}
    return {'status': 'ERROR', 'reason': 'unclassified failure or changed skip/blocked state', 'changed': regressions}


def report_with_review(run_dir, review_path=None):
    raw = read_json(run_dir / 'audit.json')
    reviews = read_json(review_path) if review_path else {}
    if review_path and reviews.get('audit_sha256') != sha256_file(run_dir / 'audit.json'):
        raise ValueError('Review does not identify the exact audit result')
    reviewed = reviews.get('decisions', {})
    if not set(reviewed) <= set(raw['defects']):
        raise ValueError('Review contains defect IDs outside this audit')
    counts = Counter()
    rows = {}
    for key, result in raw['defects'].items():
        review = reviewed.get(key)
        status = result['status']
        if review:
            if (status not in {'DETECTED', 'SURVIVED'} or not review.get('reviewer')
                    or review['reviewer'] == raw['executor'] or not review.get('basis')):
                raise ValueError(f'{key}: independent business evidence review is required')
            if review['decision'] == 'EXCLUDE':
                status = 'EXCLUDED'
            elif review['decision'] == 'CONFIRM':
                status = {'DETECTED': 'CAUGHT', 'SURVIVED': 'MISSED'}[status]
            else:
                raise ValueError(f'{key}: unsupported review decision')
        rows[key] = {'status': status, 'review': review, 'profiles': result.get('profiles', {})}
        counts[status] += 1
    denominator = counts['CAUGHT'] + counts['MISSED']
    summary = {
        'candidate': raw['candidate'], 'audit_sha256': sha256_file(run_dir / 'audit.json'),
        'counts': dict(counts), 'reviewed_denominator': denominator,
        'business_detection_rate': counts['CAUGHT'] / denominator if denominator else None,
        'defects': rows,
    }
    write_json(run_dir / 'summary.json', summary)
    print(json.dumps({key: value for key, value in summary.items() if key != 'defects'}, ensure_ascii=False))


def run(args, catalog, run_dir):
    if not args.authorize_offline:
        raise ValueError('This command requires explicit offline test authorization')
    if not re.fullmatch(r'[0-9a-f]{40}', args.candidate) or args.timeout <= 0 or not args.executor.strip():
        raise ValueError('Supply an exact committed SHA, execution identity and finite profile timeout')
    keys = list(dict.fromkeys(args.defect or catalog))
    selected = {key: catalog[key] for key in keys}
    profiles = list(dict.fromkeys(args.profile or PROFILES[:2]))
    run_dir.mkdir(parents=True, exist_ok=False)
    scratch = (run_dir / 'scratch').resolve()
    if not scratch.is_relative_to(run_dir):
        raise ValueError('Scratch directory escaped the audit run')
    scratch.mkdir()
    write_json(run_dir / 'catalog.json', selected)
    raw = {'candidate': args.candidate, 'executor': args.executor, 'profiles': profiles, 'baseline': None,
           'defects': {key: {'status': 'NOT_RUN'} for key in keys}}
    write_json(run_dir / 'audit.json', raw)
    baseline = execute_copy(scratch, run_dir / 'baseline', args.candidate, profiles, args.timeout)
    raw['baseline'] = baseline
    write_json(run_dir / 'audit.json', raw)
    if any(entry['status'] != 'COMPLETED' or entry['exit_code'] != 0 or set(entry['rows'].values()) - {'PASS', 'SKIP'}
           or 'PASS' not in entry['rows'].values() for entry in baseline['profiles'].values()):
        raise ValueError('Baseline unavailable or not green. No mutants executed.')
    for key, item in selected.items():
        evidence = run_dir / key
        try:
            observed = execute_copy(scratch, evidence, args.candidate, profiles, args.timeout, item)
            decisions = {name: compare(baseline['profiles'][name], entry)
                         for name, entry in observed['profiles'].items()}
            statuses = {entry['status'] for entry in decisions.values()}
            if 'ERROR' in statuses:
                status = 'ERROR'
            elif 'DETECTED' in statuses:
                status = 'DETECTED'
            else:
                status = 'SURVIVED'
            raw['defects'][key] = {'status': status, 'profiles': decisions, 'evidence': observed}
        except InvalidMutation as error:
            raw['defects'][key] = {'status': 'INVALID', 'reason': str(error)}
        except (OSError, KeyError, ValueError, subprocess.SubprocessError) as error:
            raw['defects'][key] = {'status': 'ERROR', 'reason': str(error)}
        write_json(run_dir / 'audit.json', raw)
        print(f'{key}: {raw["defects"][key]["status"]}', flush=True)
    report_with_review(run_dir)
    return 1 if any(item['status'] in {'ERROR', 'INVALID', 'NOT_RUN'} for item in raw['defects'].values()) else 0


def main():
    parser = ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    commands.add_parser('list')
    execute = commands.add_parser('run')
    execute.add_argument('run_id')
    execute.add_argument('--candidate', required=True)
    execute.add_argument('--executor', required=True)
    execute.add_argument('--profile', action='append', choices=PROFILES)
    execute.add_argument('--defect', action='append')
    execute.add_argument('--timeout', type=int, default=1800, help='seconds per profile')
    execute.add_argument('--authorize-offline', action='store_true')
    report = commands.add_parser('report')
    report.add_argument('run_id')
    report.add_argument('--review', type=Path)
    args = parser.parse_args()
    try:
        catalog = validate_catalog()
        if args.command == 'list':
            for key, item in catalog.items():
                print(f'{key}\t{item["defect"]}\t{item["contract"]}')
            return 0
        if not IDENTIFIER.fullmatch(args.run_id):
            raise ValueError('Invalid audit run ID')
        output = (ROOT / 'output' / 'mutation-audit').resolve()
        run_dir = (output / args.run_id).resolve()
        if run_dir.parent != output:
            raise ValueError('Audit run must stay under its output root')
        if args.command == 'run':
            return run(args, catalog, run_dir)
        report_with_review(run_dir, args.review)
        return 0
    except (KeyError, ValueError, OSError, subprocess.SubprocessError) as error:
        print(f'BLOCKED / {error}', file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
