import io
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

from online_trader.stdio_safety import ResilientStream, install_resilient_stdio

SRC_DIRECTORY = Path(__file__).resolve().parents[1] / 'src'


class _DeadStream(io.StringIO):
    def write(self, text):
        raise OSError(22, 'Invalid argument')

    def flush(self):
        raise OSError(22, 'Invalid argument')


class _ClosedStream(io.StringIO):
    def write(self, text):
        raise ValueError('I/O operation on closed file')


class ResilientStreamTests(unittest.TestCase):
    def test_live_stream_passes_through(self):
        target = io.StringIO()
        stream = ResilientStream(target)
        self.assertEqual(stream.write('abc'), 3)
        stream.flush()
        self.assertEqual(target.getvalue(), 'abc')
        self.assertIsNone(stream.failure_type)

    def test_dead_stream_write_and_flush_are_dropped_and_recorded_once(self):
        for dead, expected in ((_DeadStream(), 'OSError'), (_ClosedStream(), 'ValueError')):
            stream = ResilientStream(dead)
            self.assertEqual(stream.write('hello'), 5)
            self.assertEqual(stream.failure_type, expected)
            self.assertEqual(stream.write('again'), 5)
            stream.flush()

    def test_dead_stream_flush_failure_is_recorded(self):
        stream = ResilientStream(_DeadStream())
        stream.flush()
        self.assertEqual(stream.failure_type, 'OSError')

    def test_unknown_attributes_delegate_to_wrapped_stream(self):
        target = io.StringIO()
        self.assertIs(ResilientStream(target).getvalue.__self__, target)


class InstallResilientStdioTests(unittest.TestCase):
    def test_missing_streams_become_null_streams_and_printing_does_not_raise(self):
        with patch.object(sys, 'stdout', None), patch.object(sys, 'stderr', None):
            install_resilient_stdio()
            print('banner', file=sys.stderr)
            print('text')
            self.assertIsInstance(sys.stdout, ResilientStream)
            self.assertIsInstance(sys.stderr, ResilientStream)
            sys.stdout._stream.close()
            sys.stderr._stream.close()

    def test_install_is_idempotent_and_does_not_double_wrap(self):
        with patch.object(sys, 'stdout', io.StringIO()), patch.object(sys, 'stderr', io.StringIO()):
            install_resilient_stdio()
            first = (sys.stdout, sys.stderr)
            install_resilient_stdio()
            self.assertEqual((sys.stdout, sys.stderr), first)
            self.assertIsInstance(first[0]._stream, io.StringIO)


class BrokenStderrProcessTests(unittest.TestCase):
    """Reproduce the source-launcher failure: stderr is a pipe whose reader has already gone away."""

    CHILD = (
        'import sys\n'
        'sys.stdin.readline()\n'
        '{install}'
        'print("disclaimer " * 20000, file=sys.stderr)\n'
        'sys.stderr.flush()\n'
        'print("child-ok")\n'
    )

    def _run_child(self, *, install: bool) -> subprocess.CompletedProcess:
        code = self.CHILD.format(
            install='from online_trader.stdio_safety import install_resilient_stdio; install_resilient_stdio()\n'
            if install else '',
        )
        environment = os.environ | {'PYTHONPATH': str(SRC_DIRECTORY)}
        child = subprocess.Popen(
            [sys.executable, '-X', 'utf8', '-c', code],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=environment,
        )
        child.stderr.close()  # The reader disappears before the child prints, like a launcher that already exited.
        child.stdin.write(b'go\n')
        child.stdin.close()
        output = child.stdout.read()
        child.stdout.close()
        child.wait(timeout=60)
        return subprocess.CompletedProcess(child.args, child.returncode, output.decode('utf-8', 'replace'), '')

    def test_control_without_guard_fails_on_dead_stderr(self):
        self.assertNotEqual(self._run_child(install=False).returncode, 0)

    def test_guard_lets_the_process_continue_after_stderr_dies(self):
        result = self._run_child(install=True)
        self.assertEqual(result.returncode, 0)
        self.assertIn('child-ok', result.stdout)


if __name__ == '__main__':
    unittest.main()
