"""Collect two sanitized snapshots of one explicitly selected WH6 simulation terminal."""

import argparse
import json
import subprocess
import sys
from datetime import datetime
from pathlib import Path

from window_inventory import environment, inventory
from report import summarize

HERE = Path(__file__).resolve().parent
OUTPUT = HERE.parents[1] / '.local' / 'wh6-inspector'


def collect_uia(pid, hwnd, roots):
    try:
        result = subprocess.run(
            [sys.executable, '-X', 'utf8', str(HERE / 'uia_probe.py'), str(pid), str(hwnd),
             *(str(root) for root in roots if root != hwnd)],
            capture_output=True, timeout=20, creationflags=subprocess.CREATE_NO_WINDOW,
        )
        if result.returncode:
            return {'error': 'UIA worker failed', 'exit_code': result.returncode}
        return json.loads(result.stdout)
    except subprocess.TimeoutExpired:
        return {'error': 'UIA timeout after 20s'}
    except (OSError, ValueError) as exc:
        return {'error': type(exc).__name__}


def collect(pid):
    stamp = datetime.now().astimezone().isoformat(timespec='milliseconds')
    data = inventory(pid)
    if not any(
        '模拟' in window['caption'].get('labels', []) and window['caption'].get('wh6_version')
        for window in data['windows']
    ):
        raise SystemExit('未找到标题含“模拟”的 WH6 窗口，停止采集。')
    uia = {'nodes': [], 'errors': [], 'foreign_subtrees': 0}
    roots = [window['hwnd'] for window in data['windows']]
    for window in data['windows']:
        result = collect_uia(pid, window['hwnd'], roots)
        uia['nodes'].extend(result.get('nodes', []))
        uia['foreign_subtrees'] += result.get('foreign_subtrees', 0)
        if result.get('error') or result.get('errors') or result.get('truncated'):
            uia['errors'].append({'root': window['hwnd'], **{k: v for k, v in result.items() if k != 'nodes'}})
    return {
        'time': stamp, 'windows': data['windows'],
        'win32': {'nodes': data['nodes'], 'errors': data['errors']}, 'uia': uia,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--pid', type=int, required=True, help='WH6 模拟版主进程 PID')
    args = parser.parse_args()
    info = environment(args.pid)
    folder = OUTPUT / datetime.now().strftime('%Y%m%d-%H%M%S-%f')
    folder.mkdir(parents=True)
    print(folder, flush=True)
    snapshots = []
    for number in (1, 2):
        snapshot = collect(args.pid)
        snapshots.append(snapshot)
        print(number, snapshot['time'], len(snapshot['windows']), len(snapshot['win32']['nodes']),
              len(snapshot['uia']['nodes']), 'UIA errors:', len(snapshot['uia']['errors']), flush=True)
    (folder / 'environment.json').write_text(json.dumps(info, indent=2), encoding='utf-8')
    for name, key in [('windows', 'windows'), ('controls_win32', 'win32'), ('controls_uia', 'uia')]:
        document = [{'round': i, 'time': s['time'], 'data': s[key]} for i, s in enumerate(snapshots, 1)]
        (folder / f'wh6_{name}.json').write_text(json.dumps(document, ensure_ascii=False, indent=2), encoding='utf-8')
    summarize(folder)


if __name__ == '__main__':
    main()
