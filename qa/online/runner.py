"""Plan, gate and document real Windows Workbench acceptance."""

from argparse import ArgumentParser
from collections import Counter
from datetime import date, datetime, timezone
import json
from pathlib import Path
import platform
import re
import subprocess
import sys

from qa.evidence_schema import build_unified_evidence_bundle, write_evidence_bundle
from qa.online.safety import LIMITS, check_authorization, check_budget, require, utc_time
from scripts.candidate_identity import CANDIDATE_TREE_ALGORITHM, compute_candidate_identity, sha256_file


ROOT = Path(__file__).resolve().parents[2]
CATALOG = Path(__file__).with_name('manifest.json')
PHASES = ('A01 A02 A15', 'A05 A06 A07 A08 A09', 'A03 A04 A10 A11 A12', 'A13 A14 A16', 'C')
PROFILES = {
    'OnlineFullAcceptance': '',
    'OnlineReadOnly': 'A04-01 A04-02 A04-06 A12-01 A12-02 A12-03 A12-04 A12-05 A12-08',
    'OnlineSmoke': 'A01-01 A06-01 A06-05',
    'OnlineTrading': 'A05 A06 A07 A08 A09',
    'OnlineDesktop': PHASES[0],
    'OnlineHistory': 'A11 A12',
    'OnlineFault': 'A14',
    'OnlineChaos': 'C',
    'OnlineEndurance': 'A10 A16-07 A16-08',
    'PortableAcceptance': 'A01-01 A01-05 A15-05 A16-02 A16-03 A16-05 A16-06',
}
LAYERS = ('broker', 'runtime', 'workbench', 'specialized', 'cleanup')
STATUSES = ('PASS', 'FAIL', 'SKIP', 'NOT_RUN')
RUN_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9_-]{0,79}')
SUFFIX = re.compile(r'[A-Za-z0-9][A-Za-z0-9_-]{0,95}')


def load(path):
    return json.loads(path.read_text(encoding='utf-8-sig'))


def write(path, data):
    content = json.dumps(data, ensure_ascii=False, indent=2) + '\n'
    with path.open('x', encoding='utf-8') as stream:
        stream.write(content)


def now():
    return datetime.now(timezone.utc)


def selected(profile, catalog):
    prefixes = PROFILES[profile].split()
    cases = catalog['cases']
    return [case_id for phase in PHASES for case_id in cases
            if case_id.startswith(tuple(phase.split())) and (not prefixes or case_id.startswith(tuple(prefixes)))
            and (profile != 'OnlineReadOnly' or 'trade' not in cases[case_id]['permissions']
                 and 'fault' not in cases[case_id]['permissions'])]


def template(profile, catalog):
    return {
        'profile': profile,
        'candidate': {'head': '', 'tree_sha256': '', 'entry': 'source', 'artifact_sha256': ''},
        'environment': {'windows': '', 'sdk': '', 'fixture': '', 'operator': ''},
        'families': {case_id: {'enumerated': False, 'instances': []} for case_id in selected(profile, catalog)},
    }


def instances(plan, catalog):
    families = plan['families']
    require(set(families) == set(selected(plan['profile'], catalog)), '计划须包含 Profile 的每个场景族')
    index = {}
    for family_id, family in families.items():
        require(type(family['enumerated']) is bool and isinstance(family['instances'], list),
                f'{family_id} 的分母格式无效')
        require(not family['enumerated'] or family['instances'], f'{family_id} 缺少参数实例或不支持实例')
        for item in family['instances']:
            suffix = item['suffix']
            require(SUFFIX.fullmatch(suffix), f'{family_id} 的参数实例后缀无效')
            instance_id = f'{family_id}@{suffix}'
            require(instance_id not in index, f'{instance_id} 重复')
            require(isinstance(item['parameters'], dict) and item['parameters'], f'{instance_id} 缺少参数组合')
            index[instance_id] = (family_id, item)
    return index


def local_file(run_dir, reference):
    path = Path(reference)
    require(not path.is_absolute() and not path.drive and '..' not in path.parts,
            '证据须使用运行目录中的相对路径')
    path = (run_dir / path).resolve()
    require(path.is_relative_to(run_dir / 'files') and path.is_file(), '证据须为 files 下已有的脱敏文件')
    return path


def validate_candidate(candidate):
    require(re.fullmatch('[0-9a-f]{40}', candidate['head']), '需要候选完整 Git SHA')
    require(re.fullmatch('[0-9a-f]{64}', candidate['tree_sha256']), '需要候选源码树 SHA-256')
    require(candidate['entry'] in {'source', 'portable'}, '候选入口须指定 source 或 portable')
    if candidate['entry'] == 'portable':
        require(re.fullmatch('[0-9a-f]{64}', candidate['artifact_sha256']), '需要最终交付文件 SHA-256')


def check_candidate(candidate, artifact):
    validate_candidate(candidate)
    identity = compute_candidate_identity(ROOT, include_entries=False)
    require(all(identity[k] == candidate[k] for k in ('head', 'tree_sha256')), '候选源码树已变化')
    if candidate['entry'] == 'portable':
        require(artifact and artifact.is_file() and sha256_file(artifact) == candidate['artifact_sha256'],
                '最终交付文件与冻结哈希不符')


def record_result(args, run_dir, plan, index, catalog):
    _, item = index[args.instance]
    result = load(args.result)
    if result['status'] == 'PASS':
        check_candidate(plan['candidate'], args.artifact)
    artifacts = {}
    assess(run_dir, args.instance, result, item, catalog['invariants'], artifacts)
    result['artifact_hashes'] = {key: sha256_file(path) for key, path in artifacts.items()}
    (run_dir / 'results').mkdir(exist_ok=True)
    path = run_dir / 'results' / f'{args.instance}.json'
    write(path, result)
    print(path)


def review_saved_result(run_dir, instance_id, result, item, invariant_ids, artifacts):
    paths = {}
    status = assess(run_dir, instance_id, result, item, invariant_ids, paths)
    require(result.get('artifact_hashes') == {key: sha256_file(path) for key, path in paths.items()},
            '归档结果中的证据缺少校验记录或已有改动')
    artifacts.update(paths)
    return status


def begin(args, run_dir, plan, index, catalog):
    instance_id = args.instance
    family_id, item = index[instance_id]
    case = catalog['cases'][family_id]
    require(platform.system() == 'Windows', '实际工作台验收须在 Windows 执行')
    require(args.authorize_live, '未声明当次在线验收授权')
    if plan['profile'] == 'PortableAcceptance':
        require(plan['candidate']['entry'] == 'portable', 'PortableAcceptance 须使用最终交付文件')
    check_candidate(plan['candidate'], args.artifact)
    require(all(plan['environment'].get(key) for key in ('windows', 'sdk', 'fixture', 'operator')),
            '须记录实际 Windows、SDK、场景环境及独立测试执行者')
    for start in (run_dir / 'starts').glob('*.json'):
        prior_result = run_dir / 'results' / start.name
        require(prior_result.is_file(), '已有实例待归档，先独立核对并清理账户')
        prior = load(prior_result)
        require(prior.get('stop_new_actions') is False and prior.get('cleanup_verified') is True,
                '上一实例仍有待处置风险，请停止新增操作')
        _, prior_item = index[start.stem]
        review_saved_result(run_dir, start.stem, prior, prior_item, catalog['invariants'], {})
    auth = load(args.authorization)
    require(auth['candidate'] == plan['candidate'] and instance_id in auth['instances'],
            '本次授权与候选或实例不匹配')
    observed = load(args.observation)
    check_authorization(item, auth, observed, case['permissions'], now())
    date.fromisoformat(observed['trading_day'])
    before = local_file(run_dir, observed['evidence'])
    expected = local_file(run_dir, item['expected'])
    require(before != expected, '事前预期和柜台原始事实须分别提交')
    require(item['entrypoint'] and type(item['timeout_seconds']) is int and item['timeout_seconds'] > 0
            and item['preconditions'],
            '须预先登记实际入口、有限等待窗和触发条件')
    stamp = now()
    record = {
        'instance': instance_id, 'started_at': stamp.isoformat(),
        'deadline': min(stamp.timestamp() + item['timeout_seconds'], utc_time(auth['end_at']).timestamp()),
        'plan_sha256': sha256_file(run_dir / 'plan.json'),
        'catalog_sha256': sha256_file(CATALOG),
        'before': observed['evidence'], 'before_sha256': sha256_file(before),
        'expected': item['expected'], 'expected_sha256': sha256_file(expected),
        'candidate': plan['candidate'],
        'authorization': {key: auth[key] for key in ('approval_ref', 'observer', 'cleanup_plan', 'contracts', 'limits')},
    }
    (run_dir / 'starts').mkdir(exist_ok=True)
    write(run_dir / 'starts' / f'{instance_id}.json', record)
    print(json.dumps(case, ensure_ascii=False, indent=2))
    print('已记录操作前核对。真实操作由获准人员通过 Workbench 或场景明确指定的终端执行。')


def assess(run_dir, instance_id, result, item, invariant_ids, artifacts):
    status = result['status']
    require(status in STATUSES, '无效的结果状态')
    start_path = run_dir / 'starts' / f'{instance_id}.json'
    if status in {'SKIP', 'NOT_RUN'}:
        require(result.get('reason'), '跳过或未执行须记录原因')
        if status == 'SKIP':
            artifacts[f'{instance_id}/unsupported'] = local_file(run_dir, result['unsupported_evidence'])
        if start_path.is_file():
            artifacts[f'{instance_id}/cleanup'] = local_file(run_dir, result['evidence']['cleanup'])
        return status
    start = load(start_path)
    artifacts[f'{instance_id}/start'] = start_path
    require(start['plan_sha256'] == sha256_file(run_dir / 'plan.json')
            and start['catalog_sha256'] == sha256_file(CATALOG), '场景计划或目录在操作后改变')
    for key in ('expected', 'before'):
        path = local_file(run_dir, start[key])
        require(sha256_file(path) == start[f'{key}_sha256'], f'操作前证据已改变 {key}')
        artifacts[f'{instance_id}/{key}'] = path
    finished = utc_time(result['finished_at'])
    require(utc_time(start['started_at']) <= finished <= now(), '结果时间与操作开始时间矛盾')
    require(result.get('timeline') and result.get('trading_day') and result.get('configuration'),
            '缺少操作时间线、权威交易日或脱敏有效配置版本')
    date.fromisoformat(result['trading_day'])
    if status == 'FAIL':
        require(result.get('reason'), '实际失败须记录具体断言或故障')
        artifacts[f'{instance_id}/failure'] = local_file(run_dir, result['failure_evidence'])
        if result.get('cleanup_verified') is True:
            artifacts[f'{instance_id}/cleanup'] = local_file(run_dir, result['evidence']['cleanup'])
        return status
    require(finished.timestamp() <= start['deadline'], '超过预先登记的等待或授权窗口')
    require(result.get('triggered') is True and result.get('independent_review') is True,
            '需要真实触发及独立判定记录')
    require(result.get('cleanup_verified') is True and result.get('stop_new_actions') is False,
            '柜台清理未核验或仍需停止新增操作')
    after = result['after']
    require(after['independent'] is True and after['simulation_verified'] is True
            and after['unexpected_activity'] is False and after['account_alias'] == item['account_alias']
            and after['channel'] == item['channel'], '操作后独立柜台事实不完整或账户不一致')
    require(utc_time(start['started_at']) <= utc_time(after['observed_at']) <= finished, '柜台后快照时间无效')
    check_budget(start['authorization'], after, before_action=False)
    if instance_id.startswith(('A01-01@', 'A01-02@', 'A01-03@')):
        require(after['exposure']['submits'] == 0 and after['exposure']['cancels'] == 0,
                '冷启动观察窗出现报撤单，请核对并记录为 FAIL')
    invariants = result['invariants']
    require(set(invariants) == set(invariant_ids), '每条全局不变量均须有判定')
    require('PASS' in invariants.values()
            and all(value == 'PASS' or isinstance(value, str) and value.startswith('N/A:') and value[4:].strip()
                for value in invariants.values()), '全局不变量失败或缺少不适用理由')
    evidence = result['evidence']
    paths = {key: local_file(run_dir, evidence[key]) for key in LAYERS}
    require(len(set(paths.values())) == len(paths) and all(artifacts[f'{instance_id}/{key}'] not in paths.values()
                                                            for key in ('before', 'expected')),
            '须提交有不同来源和用途的独立判定、Runtime、Workbench、专项及清理证据')
    require(paths['broker'] == local_file(run_dir, after['evidence']), '后快照与柜台事实证据引用不一致')
    artifacts.update({f'{instance_id}/{key}': path for key, path in paths.items()})
    return status


def report(run_dir, plan, index, catalog):
    candidate = plan['candidate']
    validate_candidate(candidate)
    if plan['profile'] == 'PortableAcceptance':
        require(candidate['entry'] == 'portable', 'PortableAcceptance 须使用最终交付文件')
    artifacts = {'plan': run_dir / 'plan.json'}
    groups = {case_id: {'enumerated': family['enumerated'], 'instances': {}}
              for case_id, family in plan['families'].items()}
    results = run_dir / 'results'
    require(all(path.stem in index for path in results.glob('*.json')), '存在计划外结果文件')
    counts = Counter()
    for instance_id, (family_id, item) in index.items():
        path = results / f'{instance_id}.json'
        detail = '没有提交结果'
        status = 'NOT_RUN'
        triggered = False
        if path.is_file():
            artifacts[f'{instance_id}/result'] = path
            try:
                result = load(path)
                status = review_saved_result(run_dir, instance_id, result, item, catalog['invariants'], artifacts)
                detail = result.get('reason', '')
                triggered = result.get('triggered') is True and status in {'PASS', 'FAIL'}
            except (ValueError, KeyError, TypeError, OSError) as error:
                detail = f'BLOCKED / 结果证据无效 ({error})'
        groups[family_id]['instances'][instance_id] = {'status': status, 'triggered': triggered, 'detail': detail}
        counts[status] += 1
    for group in groups.values():
        values = group['instances'].values()
        group['counts'] = {status: sum(item['status'] == status for item in values) for status in STATUSES}
        group['denominator'] = len(values)
        group['triggered'] = sum(item['triggered'] for item in values)
    unenumerated = [case_id for case_id, group in groups.items() if not group['enumerated']]
    complete = not unenumerated and not counts['NOT_RUN'] and not counts['SKIP'] and bool(counts['PASS'])
    result = 'FAIL' if counts['FAIL'] else 'PASS' if complete else 'NOT_RUN'
    summary = run_dir / 'online-coverage.json'
    with summary.open('w', encoding='utf-8') as stream:
        json.dump({'result': result, 'unenumerated_families': unenumerated, 'families': groups},
                  stream, ensure_ascii=False, indent=2)
    artifacts['coverage'] = summary
    bundle = build_unified_evidence_bundle(
        output_dir=run_dir, run_id=run_dir.name, profile=plan['profile'],
        evidence_source='OPERATOR_ONLINE_ACCEPTANCE',
        candidate_commit=candidate['head'], candidate_tree_sha256=candidate['tree_sha256'],
        candidate_identity_algorithm=CANDIDATE_TREE_ALGORITHM,
        final_candidate_commit=candidate['head'], final_candidate_tree_sha256=candidate['tree_sha256'],
        candidate_changed_during_run=False, environment=plan['environment'],
        runner_scope={'entry': candidate['entry'], 'artifact_sha256': candidate['artifact_sha256'],
                      'unenumerated_families': len(unenumerated)},
        counts=counts, result=result, evidence_status='OPERATOR_REVIEWED',
        artifact_paths=artifacts, notes='独立操作者提交事实与判定；工具核对证据结构和覆盖。'
    )
    print(write_evidence_bundle(run_dir, bundle))
    return 0 if result == 'PASS' else 1


def main():
    parser = ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    plan_parser = commands.add_parser('plan', help='print an offline plan template')
    plan_parser.add_argument('profile', choices=PROFILES)
    identity = commands.add_parser('identity', help='print local candidate identity without launching the product')
    identity.add_argument('--artifact', type=Path)
    describe = commands.add_parser('describe', help='print case steps, expected outcome and evidence')
    describe.add_argument('case')
    observe = commands.add_parser('observe-ui', help='sample accessible control types, without clicking or reading text')
    observe.add_argument('pid', type=int)
    begin_parser = commands.add_parser('begin', help='record operator preflight for one scheduled instance')
    begin_parser.add_argument('run')
    begin_parser.add_argument('instance')
    begin_parser.add_argument('--authorize-live', action='store_true')
    begin_parser.add_argument('--authorization', required=True, type=Path)
    begin_parser.add_argument('--observation', required=True, type=Path)
    begin_parser.add_argument('--artifact', type=Path)
    record = commands.add_parser('record', help='validate and save the independent result for one instance')
    record.add_argument('run')
    record.add_argument('instance')
    record.add_argument('--result', required=True, type=Path)
    record.add_argument('--artifact', type=Path)
    commands.add_parser('report', help='index locally submitted results and evidence').add_argument('run')
    args = parser.parse_args()
    try:
        catalog = load(CATALOG)
        if args.command == 'plan':
            data = template(args.profile, catalog)
        elif args.command == 'identity':
            data = compute_candidate_identity(ROOT, include_entries=False)
            if args.artifact:
                data['artifact_sha256'] = sha256_file(args.artifact)
        elif args.command == 'describe':
            data = {'case': catalog['cases'][args.case], 'module': catalog['modules'].get(args.case[:3]),
                    'invariants': catalog['invariants']}
        elif args.command == 'observe-ui':
            require(platform.system() == 'Windows' and args.pid > 0, '须指定真实 Windows 工作台 PID')
            observation = subprocess.run(
                ['powershell.exe', '-NoProfile', '-NonInteractive', '-File',
                 str(CATALOG.with_name('observe-workbench.ps1')), '-WorkbenchPid', str(args.pid)],
                capture_output=True, check=True, timeout=10,
            )
            data = json.loads(observation.stdout)
        else:
            require(RUN_ID.fullmatch(args.run), '运行 ID 无效')
            run_dir = (ROOT / 'output' / 'online-acceptance' / args.run).resolve()
            plan = load(run_dir / 'plan.json')
            index = instances(plan, catalog)
            if args.command == 'report':
                return report(run_dir, plan, index, catalog)
            if args.command == 'record':
                record_result(args, run_dir, plan, index, catalog)
            else:
                begin(args, run_dir, plan, index, catalog)
            return 0
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0
    except (KeyError, OSError, ValueError, TypeError, subprocess.SubprocessError) as error:
        print(f'BLOCKED / {error}', file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
