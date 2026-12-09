"""A ten-day recorded-market continuity check in one offline broker and owner."""

from pathlib import Path

from qa.scenario_engine.models import Verdict
from qa.scenario_engine.multiday import MultiDayConfig, MultiDayEnduranceRunner


RECORDING = Path(__file__).resolve().parents[2] / 'fixtures/market/recorded/2026-11-25/market_fixture.sqlite3'
TRADING_DAYS = (
    '2026-11-25', '2026-11-26', '2026-11-27', '2026-11-30', '2026-12-01',
    '2026-12-02', '2026-12-03', '2026-12-04', '2026-12-07', '2026-12-08',
)


def run(work_dir: Path) -> dict:
    report = MultiDayEnduranceRunner(
        MultiDayConfig(scenario_name='recorded-ten-day-continuity', fixture_dbs=(RECORDING,),
                       days=len(TRADING_DAYS), trading_days=TRADING_DAYS),
        work_dir=work_dir,
    ).run()
    actual_days = tuple(row['trading_day'] for row in report['daily_summaries'])
    completed = report['verdict'] == Verdict.PASS.value and actual_days == TRADING_DAYS
    return {
        'scenario': 'D10-RECORDED-CONTINUITY',
        'status': 'PASS' if completed else 'FAIL',
        'counts': {'PASS': int(completed), 'FAIL': int(not completed), 'TOTAL': 1},
        'rounds_recorded': report['total_rounds'],
        'failure': None if completed else report['failure'] or {
            'error_type': 'AssertionError', 'message': f'Incomplete replay schedule: {actual_days!r}',
        },
        'coverage': 'RECORDED_REPLAY_AND_ROLLOVER',
        'report': 'multiday-report.json',
    }
