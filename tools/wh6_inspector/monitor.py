"""Bounded WH6 simulation observation. Only redacted changes leave the process."""

import argparse
import hmac
import json
import os
import re
import statistics
import time
from datetime import datetime
from threading import Event

from report import tables
from run_inspector import OUTPUT
from uia_probe import snapshot
from window_inventory import environment, inventory


def stamp():
    return datetime.now().astimezone().isoformat(timespec='milliseconds')


def capture(pid, key):
    def token(value):
        return hmac.digest(key, value.strip().encode(), 'sha256').hex()[:24] if value.strip() else None

    values = {}
    funds = {}

    def observe(node, value):
        if node['type'] == 'Window':
            for field, number in re.findall(r'(权益|可用资金|资金使用率)\s*[:：]\s*([0-9,.]+)', value):
                funds[field] = token(number)
        else:
            values[node['root'], node['path']] = value.strip()

    data = inventory(pid)
    windows = data['windows']
    main = next((w for w in windows if w['caption'].get('wh6_version')
                 and '模拟' in w['caption']['labels']), None)
    if not main:
        return {'error': 'simulation_window_unavailable'}
    roots = {w['hwnd'] for w in windows}
    result = {'minimized': main['minimized'], 'funds': funds, 'tables': [], 'errors': len(data['errors']),
              'windows': [[w['hwnd'], w['owner'], w['class'], w['bounds'], w['caption'].get('labels', [])]
                          for w in windows if w['class'] != 'SoPY_Status']}
    for window in windows:
        if window['class'] == 'SoPY_Status':
            continue
        hwnd = window['hwnd']
        tree = snapshot(pid, hwnd, roots - {hwnd}, observe=observe)
        result['errors'] += len(tree['errors']) + int(tree['truncated'])
        for table in tables(tree['nodes']):
            if table['domain'] == '其他':
                continue
            rows = []
            summaries = 0
            for item in tree['nodes']:
                if item['parent'] != table['path'] or item['type'] != 'ListItem':
                    continue
                cells = [values.get((hwnd, n['path']), '') for n in tree['nodes']
                         if n['parent'] == item['path'] and n['type'] == 'Text']
                if any(s.startswith('合计') for s in [values.get((hwnd, item['path']), ''), *cells[:1]]):
                    summaries += 1
                    continue
                if len(cells) != len(table['headers']):
                    result['errors'] += 1
                    continue
                row = {}
                for field, value in zip(table['headers'], cells, strict=True):
                    if value in {'买', '卖', '开', '平', '平今', '多', '空', '全成', '已撤', '已报', '部成', '废单'}:
                        row[field] = value
                    else:
                        row[field] = token(value)
                rows.append(row)
            table.update(rows=rows, summaries=summaries)
            result['tables'].append(table)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--pid', type=int, required=True)
    parser.add_argument('--seconds', type=int, default=600, choices=range(1, 1801), metavar='1..1800')
    args = parser.parse_args()
    environment(args.pid)
    folder = OUTPUT / datetime.now().strftime('monitor-%Y%m%d-%H%M%S-%f')
    folder.mkdir(parents=True)
    print(folder, flush=True)
    key = os.urandom(32)
    start = time.monotonic()
    cpu = time.process_time()
    durations = []
    failures = 0
    previous = None
    timer = Event()
    with (folder / 'samples.jsonl').open('x', encoding='utf8') as stream:
        while time.monotonic() - start < args.seconds:
            tick = time.monotonic()
            timestamp = stamp()
            try:
                state = capture(args.pid, key)
            except Exception as exc:
                state = {'error': type(exc).__name__}
            failures += int(bool(state.get('error') or state.get('errors')))
            durations.append(round((time.monotonic() - tick) * 1000, 2))
            entry = {'time': timestamp, 'ms': durations[-1], 'changed': state != previous}
            if state != previous:
                entry['state'] = state
            stream.write(json.dumps(entry, ensure_ascii=False) + '\n')
            stream.flush()
            previous = state
            timer.wait(max(0, min(tick + 1, start + args.seconds) - time.monotonic()))
    elapsed = time.monotonic() - start
    stats = {'samples': len(durations), 'failures': failures, 'seconds': round(elapsed, 2),
             'median_ms': statistics.median(durations), 'max_ms': max(durations),
             'cpu_percent_one_core': round(100 * (time.process_time() - cpu) / elapsed, 2)}
    (folder / 'stats.json').write_text(json.dumps(stats, indent=2), encoding='utf8')
    print(stats)


if __name__ == '__main__':
    main()
