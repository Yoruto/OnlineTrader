"""Report only evidence exposed by WH6. An empty list cannot prove a flat account."""

import json
from collections import Counter, defaultdict

from window_inventory import FIELDS


def tables(nodes):
    children = defaultdict(list)
    for node in nodes:
        children[node['root'], node['parent']].append(node)
    for node in nodes:
        if node['type'] not in {'List', 'DataGrid', 'Table'}:
            continue
        items = children[node['root'], node['path']]
        headers = [
            col.get('header', '未识别') for group in items if group['type'] == 'Header'
            for col in children[node['root'], group['path']] if col['type'] == 'HeaderItem'
        ]
        rows = [
            [cell.get('name', {}).get('state', 'error') for cell in children[node['root'], item['path']]
             if cell['type'] in {'Text', 'DataItem', 'Custom'}]
            for item in items if item['type'] in {'ListItem', 'DataItem'}
        ]
        if '总仓' in headers:
            domain = '持仓'
        elif '委托量' in headers:
            domain = '委托'
        elif '成交价' in headers or '成交量' in headers:
            domain = '成交'
        else:
            domain = '其他'
        yield {'hwnd': node['hwnd'], 'id': node['automation_id'], 'domain': domain, 'headers': headers,
               'rows': rows, 'path': node['path'], 'root': node['root']}


def evidence(nodes):
    words = set()
    numbers = set()
    for node in nodes:
        for key in ('caption', 'name', 'value', 'text'):
            value = node.get(key, {})
            words.update(value.get('labels', []))
            numbers.update(value.get('numeric_fields', []))
    return words, numbers


def summarize(folder):
    def read(name):
        return json.loads((folder / f'{name}.json').read_text(encoding='utf-8'))

    def save(name, lines):
        (folder / f'wh6_{name}.md').write_text('\n'.join(lines) + '\n', encoding='utf-8')

    info = read('environment')
    windows = read('wh6_windows')
    native = read('wh6_controls_win32')
    uia = read('wh6_controls_uia')
    env = ['# WH6 模拟版现场环境', '', f"采集时间 {windows[0]['time']} 至 {windows[-1]['time']}",
           f"Windows {info['windows']} · {info['architecture']} · 远程会话 {info['remote_session']}",
           f"进程 {info['exe']} · PID {info['pid']} · 文件版本 {info['file_version']}",
           f"完整性级别 {info['integrity']} · Python {info['python']} · {info['libraries']}",
           '安装来源、期货公司定制、柜台类型、登录状态及交易权限均未独立核验。', '']
    for monitor in info['monitors']:
        env.append(f"- {'主屏' if monitor['primary'] else '副屏'} {monitor['bounds']}")
    summary = ['# WH6 只读探测', '', '| 轮次 | 顶层窗口 | Win32 子窗口（可见） | UIA 节点 | 采集异常组 |',
               '|---|---:|---:|---:|---:|']
    matrix = ['# 业务数据可读性', '', '标签仅说明文本中有关键词。表头、行及字段类型见下表。人工复制与官方导出均为 NOT_TESTED。',
              '', '| 轮次 | 数据域 | Win32 标签 | UIA 标签 | 带数字的标签 |', '|---|---|---|---|---|']
    signatures = []
    native_signatures = []
    details = []
    table_summary = ['', '## UIA 表格', '', '| 轮次 | 区域 | HWND | AutomationId | 列数 | 行节点数 |',
                     '|---|---|---|---|---:|---:|']
    issues = 0
    for win, raw, auto in zip(windows, native, uia, strict=True):
        index = win['round']
        roots = win['data']
        for root in roots:
            title = root['caption']
            env.append(f"- 第 {index} 轮 HWND {root['hwnd']} · {root['class']} · DPI {root['dpi']} · "
                       f"最小化 {root['minimized']} · 标题版本 {title.get('wh6_version', '未识别')} · "
                       f"标签 {'、'.join(title.get('labels', [])) or '无'}")
        children = raw['data']['nodes']
        nodes = auto['data']['nodes']
        errors = len(raw['data']['errors']) + len(auto['data']['errors'])
        issues += errors
        visible = sum(n['visible'] for n in children)
        summary.append(f'| {index} | {len(roots)} | {len(children)}（{visible}） | {len(nodes)} | {errors} |')
        signatures.append({(n['root'], n['path'], n['hwnd'], n['type'], n['automation_id'],
                            n.get('header'), tuple(n['patterns'])) for n in nodes})
        native_signatures.append({(n['hwnd'], n['parent'], n['class'], n['visible']) for n in roots + children})
        a, amounts_a = evidence(roots + children)
        b, amounts_b = evidence(nodes)
        contract_ids = [n['automation_id'] for n in nodes if n['type'] == 'ComboBox'
                        and n.get('value', {}).get('state') == 'contract_like']
        if contract_ids:
            details.extend(['', f"第 {index} 轮符合合约格式的组合框 Value，AutomationId 为 {'、'.join(contract_ids)}。"])
        for domain, keywords in FIELDS.items():
            fields = set(keywords.split())
            values = ['、'.join(sorted(fields & group)) or '—' for group in (a, b, amounts_a | amounts_b)]
            matrix.append(f'| {index} | {domain} | ' + ' | '.join(values) + ' |')
        for table in tables(nodes):
            columns = table['headers']
            rows = table['rows']
            label = f"{table['domain']} · HWND {table['hwnd']} · AutomationId {table['id']}"
            table_summary.append(f"| {index} | {table['domain']} | {table['hwnd']} | {table['id']} | "
                                 f"{len(columns)} | {len(rows)} |")
            details.extend(['', f'## 第 {index} 轮 · {label}', '',
                            f"UIA 根 {table['root']}，节点 {table['path']}。发现 {len(rows)} 个行节点。"])
            if not rows:
                details.append('仅可判断表头可读性。无行样本，无法验证数据内容或完整性。')
            elif any(len(row) != len(columns) for row in rows):
                details.append('行列数不一致，按位置映射需复核。')
            details.extend(['', '| 顺序 | 列名 | 单元格状态与计数 |', '|---:|---|---|'])
            for i, col in enumerate(columns):
                counts = Counter(row[i] if len(row) == len(columns) else 'unaligned' for row in rows)
                states = '、'.join(f'{name} × {count}' for name, count in counts.items())
                details.append(f"| {i + 1} | {col} | {states or 'NOT_TESTED'} |")
    summary.extend(table_summary)
    summary.extend(['', '## 两轮结构对比', ''])
    for name, pair in [('Win32', native_signatures), ('UIA', signatures)]:
        first, second = pair
        summary.append(f'- {name} 共有 {len(first & second)} 项，仅首轮 {len(first - second)} 项，仅次轮 {len(second - first)} 项。')
    summary.extend(['', '建议补充非空行与跨刷新证据。两轮结构相同不能证明实时更新、全部分页或业务数量正确。',
                    '本次仅观察公开属性，未调用交易接口、复制、导出或执行指令。',
                    '表格字段见 [可读性矩阵](wh6_readability_matrix.md)。'])
    if issues:
        summary.append('存在未完成的采集，请检查 JSON 的 errors 字段并复采。')
    save('environment', env)
    save('readability_matrix', matrix + details)
    save('probe_summary', summary)
