import unittest

from online_trader.scheduling.clock import ClockSample
from online_trader.scheduling.timers import due_check, recover_timer, timer_record


class TimerRecoveryTests(unittest.TestCase):
    def test_monotonic_values_from_another_boot_are_not_compared(self):
        start = ClockSample('2026-11-13T01:40:00Z', '1000', 'a' * 32)
        restarted = ClockSample('2026-11-13T01:41:01Z', '20000000000000', 'b' * 32)
        timer = timer_record('ENTRY_CONFIRM', 'entry-1', 'submit-1', start, 60, strict=True)
        self.assertIsNone(due_check(timer, restarted, 'entry-1'))
        self.assertEqual(recover_timer(timer, restarted, None), 'TIMER_RECOVERY_UNCERTAIN')
        self.assertEqual(timer['start_mono_ns'], '1000')
        self.assertIsNone(due_check(timer, restarted, 'entry-1'))

    def test_proved_utc_elapsed_is_rebased_conservatively(self):
        first = ClockSample('2026-11-13T01:40:00Z', '20000000000000', 'a' * 32)
        current = ClockSample('2026-11-13T01:41:00.010Z', '0', 'b' * 32)
        timer = timer_record(
            'ENTRY_CONFIRM',
            'entry-1',
            'submit-1',
            first,
            60,
            strict=True,
            utc_error_ns='5000000',
        )
        self.assertEqual(recover_timer(timer, current, '5000000'), 'TIMER_REBASED')
        self.assertIsNone(due_check(timer, current, 'entry-1'))
        progressed = ClockSample(current.now_utc, '1', current.clock_epoch)
        self.assertIsNone(due_check(timer, progressed, 'entry-2'))
        event = due_check(timer, progressed, 'entry-1')
        self.assertEqual((event['start_event_id'], event['lateness_ns']), ('submit-1', '1'))
