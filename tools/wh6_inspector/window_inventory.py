"""WH6 metadata only. Never send window messages or copy arbitrary window text to disk."""

import ctypes
import platform
import re
import sys
from ctypes import wintypes
from importlib.metadata import version
from pathlib import Path

import win32api
import win32con
import win32gui
import win32process
import win32security

USER = ctypes.WinDLL('user32', use_last_error=True)
USER.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
USER.GetDpiForWindow.argtypes = [wintypes.HWND]
USER.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))

FIELDS = {
    '当前账户': '账号 账户 资金帐号 资金账号 帐号 客户号',
    '合约': '合约 代码 交易所 品种 合约代码 行情',
    '持仓': '持仓 可平 今仓 昨仓 多空 持仓量 持仓均价 方向 总持仓 总仓 可平数量 今可用',
    '委托': '委托 报单 挂单 撤单 委托价 委托量 已成 未成 剩余 状态 委托编号 委托时间 报单量 开平',
    '成交': '成交 成交价 成交量 成交时间 成交编号 手数',
    '资金': '资金 权益 可用 可用资金 保证金 风险度 资金使用率 盈亏 余额',
    '连接状态': '已登录 未登录 已连接 未连接 断线 重连 连接正常 已断开 登录成功',
    '异常信息': '拒单 废单 错误 失败 确认 提示 警告 公告',
}
EXTRA = '模拟 文华 赢顺 WH6 买入 卖出 开仓 平仓 下单 交易 方向 买卖 开平 价格 手数 数量 查询 复制 全选 导出 登录'
LABELS = set(' '.join([*FIELDS.values(), EXTRA]).split())


def describe(value):
    if value is None:
        return {'state': 'unavailable'}
    text = value.strip()
    if not text:
        return {'state': 'empty'}
    if re.fullmatch(r'[a-zA-Z]{1,3}[0-9]{3,4}', text):
        return {'state': 'contract_like'}
    if text in {'多', '空', '买', '卖', '多头', '空头'}:
        return {'state': 'direction'}
    if re.fullmatch(r'[+-]?0+(?:[.]0+)?%?', text):
        return {'state': 'zero'}
    if re.fullmatch(r'[+-]?[0-9,]+(?:[.][0-9]+)?%?', text):
        return {'state': 'numeric'}
    result = {'state': 'text', 'labels': sorted(word for word in LABELS if word in text)}
    # Keep only evidence of a labelled numeric field, never the amount or its length.
    amounts = re.findall(r'(权益|可用资金|可用|保证金|风险度|资金使用率|盈亏|余额)\s*[:：=]\s*[+-]?[0-9]', text)
    if amounts:
        result['numeric_fields'] = sorted(set(amounts))
    release = re.search(r'(?i)wh6.{0,12}?ver([0-9]+(?:[.][0-9]+){1,3})', text)
    if release:
        result['wh6_version'] = release[1]
    if '模拟' in text and re.search(r'[0-9]+[*]{2,}[0-9]+', text):
        result['masked_account_present'] = True
    return result


def class_name(value):
    # Dynamic Afx classes can include handles. Keep structural names only.
    if value.startswith('Afx:'):
        return 'Afx:<dynamic>'
    if value == '#32770':
        return value
    if not re.fullmatch(r'[a-zA-Z0-9_:#. -]{1,96}', value):
        return '<masked>' if value else ''
    return re.sub(r'[0-9]{5,}', '<digits>', value)


def caption(hwnd):
    # On foreign windows GetWindowTextW reads the system caption cache.
    buf = ctypes.create_unicode_buffer(512)
    ctypes.set_last_error(0)
    count = USER.GetWindowTextW(hwnd, buf, len(buf))
    if not count and ctypes.get_last_error():
        return {'state': 'error'}
    return describe(buf.value)


def owner_pid(hwnd):
    return win32process.GetWindowThreadProcessId(hwnd)[1]


def integrity(process):
    try:
        token = win32security.OpenProcessToken(process, win32con.TOKEN_QUERY)
        try:
            sid = win32security.GetTokenInformation(token, win32security.TokenIntegrityLevel)
            if isinstance(sid, tuple):
                sid = sid[0]
            return sid.GetSubAuthority(sid.GetSubAuthorityCount() - 1)
        finally:
            token.Close()
    except (win32api.error, AttributeError, TypeError):
        return None


def environment(pid):
    process = win32api.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    try:
        query = ctypes.WinDLL('kernel32', use_last_error=True).QueryFullProcessImageNameW
        query.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
        buffer = ctypes.create_unicode_buffer(32768)
        size = wintypes.DWORD(len(buffer))
        if not query(int(process), 0, buffer, ctypes.byref(size)):
            raise ctypes.WinError(ctypes.get_last_error())
        path = Path(buffer.value)
        if path.name.lower() != 'mytrader_wh.exe':
            raise SystemExit('目标进程不是 mytrader_wh.exe')
        target_level = integrity(process)
    finally:
        process.Close()
    current_level = integrity(win32api.GetCurrentProcess())
    info = win32api.GetFileVersionInfo(str(path), chr(92))
    ms, ls = info['FileVersionMS'], info['FileVersionLS']
    return {
        'pid': pid, 'exe': path.name, 'file_version': f'{ms >> 16}.{ms & 65535}.{ls >> 16}.{ls & 65535}',
        'windows': platform.version(), 'architecture': platform.machine(), 'python': sys.version.split()[0],
        'libraries': {name: version(name) for name in ('comtypes', 'pywin32')},
        'integrity': {'target': target_level, 'inspector': current_level},
        'remote_session': bool(USER.GetSystemMetrics(0x1000)),
        'monitors': [{'bounds': list(rect), 'primary': bool(win32api.GetMonitorInfo(handle)['Flags'] & 1)}
                     for handle, _, rect in win32api.EnumDisplayMonitors()],
    }


def inventory(pid):
    roots = []
    nodes = []
    errors = []

    def record(hwnd, root):
        try:
            if owner_pid(hwnd) != pid:
                return True
            visible = bool(win32gui.IsWindowVisible(hwnd))
            if root is None and not visible:
                return True
            kind = win32gui.GetClassName(hwnd)
            is_edit = 'edit' in kind.lower()
            node = {
                'hwnd': hwnd, 'root': root or hwnd, 'visible': visible,
                'parent': win32gui.GetParent(hwnd) if root else None,
                'owner': win32gui.GetWindow(hwnd, win32con.GW_OWNER) if not root else None,
                'class': class_name(kind), 'bounds': list(win32gui.GetWindowRect(hwnd)),
                'caption': {'state': 'excluded'} if is_edit or not visible else caption(hwnd),
            }
            if root is None:
                node['dpi'] = USER.GetDpiForWindow(hwnd)
                node['minimized'] = bool(win32gui.IsIconic(hwnd))
                roots.append(node)
            else:
                nodes.append(node)
        except win32gui.error as exc:
            errors.append({'hwnd': hwnd, 'code': exc.winerror})
        return True

    win32gui.EnumWindows(record, None)
    for root in roots:
        win32gui.EnumChildWindows(root['hwnd'], record, root['hwnd'])
    return {'windows': roots, 'nodes': nodes, 'errors': errors}
