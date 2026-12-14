"""One bounded, read-only UI Automation raw-view snapshot in a disposable process."""

import json
import re
import sys
from collections import deque

from window_inventory import class_name, describe, environment, owner_pid

import comtypes.client

UIA = comtypes.client.GetModule('UIAutomationCore.dll')
TYPES = {getattr(UIA, key): key[4:-13] for key in dir(UIA) if key.endswith('ControlTypeId') and key.startswith('UIA_')}
PATTERNS = {
    key[6:-len('PatternAvailablePropertyId')]: getattr(UIA, key)
    for key in dir(UIA) if key.startswith('UIA_Is') and key.endswith('PatternAvailablePropertyId')
}
LIMIT = 3000


def sample(element, row):
    if element.CachedIsPassword or row['type'] == 'Edit':
        row['name'] = {'state': 'excluded'}
        return
    name = element.CachedName or ''
    row['name'] = describe(name)
    if row['type'] == 'HeaderItem' and re.fullmatch(r'[\u4e00-\u9fff()（）]{1,16}', name):
        row['header'] = name
    if row['offscreen']:
        return
    if 'Value' in row['patterns']:
        try:
            row['value'] = describe(element.GetCurrentPropertyValue(UIA.UIA_ValueValuePropertyId))
        except (comtypes.COMError, AttributeError, TypeError):
            row['value'] = {'state': 'error'}
    if 'Grid' in row['patterns']:
        try:
            row['rows'] = element.GetCurrentPropertyValue(UIA.UIA_GridRowCountPropertyId)
            row['columns'] = element.GetCurrentPropertyValue(UIA.UIA_GridColumnCountPropertyId)
        except comtypes.COMError:
            row['grid_error'] = True
    if 'Text' in row['patterns'] and row['type'] in {'Text', 'Document'}:
        try:
            pattern = element.GetCurrentPattern(UIA.UIA_TextPatternId).QueryInterface(UIA.IUIAutomationTextPattern)
            row['text'] = describe(pattern.DocumentRange.GetText(256))
        except (comtypes.COMError, ValueError, AttributeError):
            row['text'] = {'state': 'error'}


def snapshot(pid, hwnd, other_roots, *, observe=None):
    environment(pid)
    if owner_pid(hwnd) != pid:
        raise ValueError('Window owner changed')
    client = comtypes.client.CreateObject(UIA.CUIAutomation, interface=UIA.IUIAutomation)
    cache = client.CreateCacheRequest()
    cache.TreeScope = UIA.TreeScope_Subtree
    cache.TreeFilter = client.RawViewCondition
    for prop in ('ProcessId', 'NativeWindowHandle', 'ControlType', 'ClassName', 'AutomationId', 'Name',
                 'IsPassword', 'IsOffscreen', 'BoundingRectangle', 'IsEnabled'):
        cache.AddProperty(getattr(UIA, f'UIA_{prop}PropertyId'))
    for prop in PATTERNS.values():
        cache.AddProperty(prop)
    root = client.ElementFromHandleBuildCache(hwnd, cache)
    if root.CachedProcessId != pid:
        raise ValueError('UIA owner changed')
    queue = deque([(root, '0', None)])
    rows = []
    errors = []
    skipped = 0
    truncated = False
    while queue:
        element, path, parent = queue.popleft()
        try:
            if element.CachedProcessId != pid:
                skipped += 1
                continue
            if parent is not None and element.CachedNativeWindowHandle in other_roots:
                continue
            rect = element.CachedBoundingRectangle
            automation_id = element.CachedAutomationId or ''
            row = {
                'root': hwnd, 'path': path, 'parent': parent, 'hwnd': element.CachedNativeWindowHandle or 0,
                'class': class_name(element.CachedClassName or ''),
                'type': TYPES.get(element.CachedControlType, 'Unknown'),
                'automation_id': automation_id if re.fullmatch(r'[0-9]{0,5}', automation_id) else '<masked>',
                'offscreen': bool(element.CachedIsOffscreen), 'enabled': bool(element.CachedIsEnabled),
                'bounds': [rect.left, rect.top, rect.right, rect.bottom],
                'patterns': sorted(name for name, prop in PATTERNS.items() if element.GetCachedPropertyValue(prop)),
            }
            rows.append(row)
            sample(element, row)
            if observe and row['type'] in {'Text', 'ListItem', 'Window'} and not element.CachedIsPassword:
                observe(row, element.CachedName or '')
            children = element.GetCachedChildren()
            if children:
                for index in range(children.Length):
                    if len(rows) + len(queue) >= LIMIT:
                        truncated = True
                        break
                    queue.append((children.GetElement(index), f'{path}.{index}', path))
        except (comtypes.COMError, ValueError) as exc:
            errors.append({'path': path, 'code': getattr(exc, 'hresult', type(exc).__name__)})
    return {'nodes': rows, 'errors': errors, 'foreign_subtrees': skipped, 'truncated': truncated}


if __name__ == '__main__':
    print(json.dumps(snapshot(int(sys.argv[1]), int(sys.argv[2]), set(map(int, sys.argv[3:])))))
