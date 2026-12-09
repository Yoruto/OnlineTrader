"""Pre-action review for operator-driven simulation acceptance."""

from datetime import datetime, timezone
import re


CHANNELS = {'TQKQ', 'SIMNOW_REGULAR', 'SIMNOW_7X24'}
LIMITS = ('single_order_lots', 'symbol_position_lots', 'total_position_lots', 'submits', 'cancels')
CONTRACT = re.compile(r'(?:SHFE|INE|DCE|CZCE|CFFEX|GFEX)\.[A-Za-z]+[0-9]{3,4}')


def require(condition, message):
    if not condition:
        raise ValueError(message)


def utc_time(value):
    parsed = datetime.fromisoformat(value)
    require(parsed.utcoffset() is not None, '时间必须带时区')
    return parsed.astimezone(timezone.utc)


def check_budget(authorization, observation, *, before_action):
    limits = authorization['limits']
    exposure = observation['exposure']
    for key in LIMITS:
        bound = limits[key]
        actual = exposure[key]
        require(type(bound) is int and bound >= 0, f'授权预算无效 {key}')
        require(type(actual) is int and 0 <= actual <= bound, f'柜台观察超出预算或数值无效 {key}')
    symbols = observation['observed_symbols']
    require(isinstance(symbols, list), '持仓和活动委托合约须列为数组')
    require(set(symbols) <= set(authorization['contracts']), '发现白名单外的活动委托或持仓')
    if before_action:
        require(not observation['unexpected_activity'], '发现意外委托，停止新增操作并核对柜台')


def check_authorization(instance, authorization, observation, required, now):
    require(instance['channel'] in CHANNELS, '只接受明确的模拟通道')
    require(authorization['isolated'] is True, '需要隔离测试环境')
    require(authorization['account_aliases'].get(instance['account_alias']) == instance['channel'],
            '模拟账号及通道不在授权白名单')
    require(observation['simulation_verified'] is True and observation['independent'] is True,
            '需要独立可用的模拟账户核验')
    require(observation['channel'] == instance['channel']
            and observation['account_alias'] == instance['account_alias'], '柜台观察与目标账号不一致')
    require(observation.get('unexpected_activity') is False, '意外活动未知或已发现，停止新增操作')
    for field in ('approval_ref', 'observer', 'cleanup_plan'):
        require(isinstance(authorization[field], str) and authorization[field].strip(), f'须填写 {field}')
    permissions = set(authorization['permissions'])
    required = set(required) | set(instance['extra_permissions'])
    require(required <= permissions <= {'connect', 'trade', 'fault'}, '缺少授权或操作权限无效')
    start = utc_time(authorization['start_at'])
    end = utc_time(authorization['end_at'])
    observed_at = utc_time(observation['observed_at'])
    max_age = authorization['max_observation_age_seconds']
    require(type(max_age) is int and max_age > 0, '独立柜台快照须有有限的有效期')
    require(start <= observed_at <= now < end and (now - observed_at).total_seconds() <= max_age,
            '超出执行窗口或柜台快照已过期')
    contracts = authorization['contracts']
    require(isinstance(contracts, list) and all(CONTRACT.fullmatch(symbol) for symbol in contracts),
            '合约白名单须使用交易所及具体合约月')
    if 'trade' in required:
        require(contracts and all(authorization['limits'][key] > 0 for key in LIMITS[:3])
                and any(authorization['limits'][key] > 0 for key in LIMITS[3:]),
                '交易实例需要明确的合约、仓位和报撤单预算')
    else:
        require(all(authorization['limits'][key] == 0 for key in LIMITS[3:]), '只读实例报撤单预算须为零')
    check_budget(authorization, observation, before_action=True)
