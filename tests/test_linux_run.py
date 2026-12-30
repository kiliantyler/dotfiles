"""`linux-run` keeps "no Linux machine ran this" apart from the command's own failure."""
from pathlib import Path
import subprocess
import tempfile
import unittest

SCRIPT = Path(__file__).resolve().parents[1] / 'dotfiles/private_dot_local/bin/executable_linux-run'
READY = 'echo "bx_test1234 ready in 1.0s"\n'
BUSY = {code: f'''echo '{{"code":"{code}","event":"error","status":429}}'\nexit 1\n'''
        for code in ('limit_reached', 'rate_limited')}  # too many machines at once, too many starts a minute


class LinuxRunTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.bin = self.dir / 'bin'
        self.bin.mkdir()
        self.fake('sleep', 'exit 0\n')

    def fake(self, name, body):
        path = self.bin / name
        path.write_text('#!/bin/sh\n' + body)
        path.chmod(0o755)

    def run_it(self, **env):
        return subprocess.run(['/bin/bash', str(SCRIPT), 'bun test'], cwd=self.dir, capture_output=True, text=True,
                              env={'HOME': str(self.dir), 'TMPDIR': str(self.dir),
                                   'PATH': f'{self.bin}:/usr/bin:/bin', **env}).returncode

    def test_a_failing_command_keeps_its_exit_code(self):
        self.fake('boat', READY + 'exit 1\n')
        self.assertEqual(self.run_it(), 1)

    def test_a_busy_account_is_retried_until_a_machine_runs_the_command(self):
        for code, busy in BUSY.items():
            with self.subTest(code):
                seen = self.dir / code
                self.fake('boat', f'if [ ! -e "{seen}" ]; then : > "{seen}"\n{busy}fi\n{READY}exit 0\n')
                self.assertEqual(self.run_it(), 0)

    def test_an_account_that_stays_busy_exits_75(self):
        self.fake('boat', BUSY['limit_reached'])
        self.assertEqual(self.run_it(LINUX_RUN_WAITS='1'), 75)

    def test_any_other_refusal_exits_75(self):
        self.fake('boat', 'echo "not signed in" >&2\nexit 1\n')
        self.assertEqual(self.run_it(), 75)


if __name__ == '__main__':
    unittest.main()
