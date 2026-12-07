"""Standalone Trading Runtime CLI (read-only queries, runtime host, clock & parameter tools)."""

import argparse
import json
from pathlib import Path
import sys

from online_trader.errors import TraderError


def main(argv=None):
    parser = argparse.ArgumentParser(description='OnlineTrader 独立交易运行时与离线参数工具')
    commands = parser.add_subparsers(dest='action', required=True)

    runtime = commands.add_parser('runtime', help='以便携配置核对或运行独立模拟执行器')
    runtime_actions = runtime.add_subparsers(dest='runtime_action', required=True)
    runtime_actions.add_parser('schema', help='输出独立运行时接口的 JSON Schema')
    for name, help_text in (
        ('inspect', '脱敏核对配置，不连接账户'),
        ('run', '独立启动模拟执行器，默认停开'),
        ('status', '通过独立通信进程查询执行器'),
        ('watch', '订阅执行器状态的有序变化'),
        ('account', '只读登录模拟柜台并查询资金、持仓、委托和成交'),
        ('history', '读取由柜台快照重建的账户历史缓存'),
        ('report', '读取由柜台快照重建的账户收益与成交'),
        ('quotes', '通过配置的行情身份只读查询合约报价'),
        ('catalog', '通过配置的行情身份只读查询期货合约目录'),
    ):
        command = runtime_actions.add_parser(name, help=help_text)
        command.add_argument('--root', type=Path, required=True)
        command.add_argument('--account', help='runtime.json 中的账户 ID，省略时按已配置的账户')
        if name == 'account':
            command.add_argument('--attached', action='store_true', help='读取已运行执行器的全账户截面')
        if name == 'run':
            command.add_argument('--mode', choices=('strategy',), default='strategy')
            command.add_argument('--use-profile-file', action='store_true', help='本次以明确选定的参数文件建立新范围')
            command.add_argument('--desktop-bootstrap', action='store_true', help=argparse.SUPPRESS)
            command.add_argument('--trusted-workbench-pid', type=int, default=None, help=argparse.SUPPRESS)
        if name == 'history':
            from online_trader.runtime.account_cache import SECTIONS

            command.add_argument('--before', help='上页输出的历史游标')
            command.add_argument('--limit', type=int)
            command.add_argument('--from-day', help='柜台交易日起点 YYYY-MM-DD')
            command.add_argument('--to-day', help='柜台交易日终点 YYYY-MM-DD')
            command.add_argument('--section', choices=SECTIONS, help='按日期查询的记录类型，默认覆盖情况')
            command.add_argument('--contract', help='按合约筛选指定记录类型')
            command.add_argument('--cursor', help='日期查询返回的下一页游标')
        if name == 'report':
            command.add_argument('--checkpoint-event-seq', help='读取指定的已提交账本水位')
            command.add_argument('--output', type=Path, help='可选：将报表导出到指定文件（支持 .xlsx / .csv / .json）')
            command.add_argument(
                '--format',
                choices=('json', 'csv', 'xlsx'),
                help='导出格式，省略时按输出文件扩展名推断',
            )
            command.add_argument(
                '--table',
                choices=('daily', 'by_contract', 'trades', 'orders'),
                default='trades',
                help='CSV 导出时的表名，默认 trades',
            )
            command.add_argument('--day', help='导出指定交易日（YYYY-MM-DD）的多 Sheet 交易日报')
            command.add_argument('--from-day', help='筛选起始交易日 YYYY-MM-DD')
            command.add_argument('--to-day', help='筛选结束交易日 YYYY-MM-DD')
            command.add_argument('--overwrite', action='store_true', help='允许覆盖已存在的导出文件')
        if name == 'quotes':
            command.add_argument('--symbol', action='append', help='合约代码，可重复指定，默认使用策略配置品种')

    runtime_view = commands.add_parser('runtime-view-process', help=argparse.SUPPRESS)
    runtime_view.add_argument('--pipe', required=True)
    runtime_view.add_argument('--account-key', required=True)
    runtime_view.add_argument('--root', type=Path, required=True)
    runtime_view.add_argument('--ledger', type=Path, required=True)
    runtime_view.add_argument('--history', type=Path, required=True)

    data = commands.add_parser('data', help='离线行情与偏移计算辅助')
    data_actions = data.add_subparsers(dest='data_action', required=True)
    offset_inputs = data_actions.add_parser('offset-inputs', help='只读取得当前合约的 DSV 偏移计算行情输入')
    for field in ('store', 'profile', 'output'):
        offset_inputs.add_argument('--' + field, type=Path, required=True)
    offset_inputs.add_argument('--account-id', required=True)
    offset_inputs.add_argument('--formula', required=True)
    offset_inputs.add_argument('--as-of-date')

    compare = commands.add_parser('compare', help='只读时钟核对工具')
    compare_actions = compare.add_subparsers(dest='compare_action', required=True)
    clock = compare_actions.add_parser('clock', help='只读核对本机时间与授时参考')
    clock.add_argument('--output', type=Path, required=True)

    from online_trader.configuration.commands import add_parameter_parser

    add_parameter_parser(commands)

    args = parser.parse_args(argv)
    try:
        if args.action == 'runtime':
            from online_trader.runtime.standalone import run_cli

            return run_cli(args)
        if args.action == 'runtime-view-process':
            from online_trader.runtime.view_process import serve

            return serve(args.pipe, args.account_key, args.root, args.ledger, args.history)
        if args.action == 'data' and args.data_action == 'offset-inputs':
            from online_trader.accounts import AccountStore
            from online_trader.configuration.files import load_profile, publish_new_bytes
            from online_trader.contracts.codec import canonical_bytes
            from online_trader.runtime.startup_metadata import OffsetQuoteTimeError, read_offset_inputs

            reference = AccountStore(args.store).credential_reference(args.account_id)
            try:
                result = read_offset_inputs(
                    reference,
                    load_profile(args.profile),
                    args.formula,
                    as_of_date=args.as_of_date,
                )
            except OffsetQuoteTimeError as error:
                publish_new_bytes(
                    canonical_bytes({
                        'status': 'QUOTE_TIME_REJECTED',
                        'code': error.code,
                        'quote_time_quality': error.quality,
                    }),
                    args.output,
                )
                raise
            publish_new_bytes(canonical_bytes(result), args.output)
            return 0
        if args.action == 'compare':
            from online_trader.configuration.files import publish_new_bytes
            from online_trader.contracts.codec import canonical_bytes
            from online_trader.scheduling.reference import clock_observation, measure_reference

            result = clock_observation(measure_reference())
            publish_new_bytes(canonical_bytes(result), args.output)
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 2 if not result['system_aligned'] else 0
        if args.action == 'parameters':
            from online_trader.configuration.commands import run_parameters

            return run_parameters(args)
        return 0
    except TraderError as exc:
        print(f'{exc.code}: {exc}', file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
