"""`linux-run` shares started machines, and keeps "no machine ran this" apart from the command's own failure."""
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

SCRIPT = Path(__file__).resolve().parents[1] / 'dotfiles/private_dot_local/bin/executable_linux-run'
# Boat's own answers: too many machines at once, too many starts a minute, a machine that is gone.
REFUSALS = {code: f'''echo '{{"code":"{code}","event":"error","status":429}}'; exit 1'''
            for code in ('limit_reached', 'rate_limited')}
BOAT = r'''
machines="$HOME/machines"; mkdir -p "$machines"
gone() { echo '{"code":"not_found","event":"error","status":404}'; exit 1; }
case "$1" in
    new)
        if [ -e "$HOME/refuse-once" ]; then rm "$HOME/refuse-once"; REFUSAL; fi
        echo start >> "$HOME/starts"
        id="bx_test000$(wc -l < "$HOME/starts" | tr -d ' ')"; : > "$machines/$id"
        echo "{\"event\":\"created\",\"id\":\"$id\"}"; echo "{\"event\":\"ready\",\"id\":\"$id\"}" ;;
    extend | push) [ -e "$machines/$2" ] || gone ;;
    exec) [ -e "$machines/$2" ] || gone; printf '%s\n' '{"data":"working\n","type":"stdout"}'
        [ -z "$LOSE_MACHINE" ] || { rm "$machines/$2"; gone; }
        printf '%s\n' '{"exitCode":'"${COMMAND_EXIT:-0}"',"type":"exit"}'; exit "${COMMAND_EXIT:-0}" ;;
    *) echo "unexpected: $*" >&2; exit 2 ;;
esac
'''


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

    def starts(self):
        return len((self.dir / 'starts').read_text().splitlines())

    def test_a_failing_command_keeps_its_exit_code(self):
        self.fake('boat', BOAT)
        self.assertEqual(self.run_it(COMMAND_EXIT='7'), 7)

    def test_commands_share_a_machine_until_it_is_gone(self):
        self.fake('boat', BOAT)
        self.assertEqual([self.run_it(), self.run_it(), self.starts()], [0, 0, 1])
        for machine in (self.dir / 'machines').iterdir():
            machine.unlink()
        self.assertEqual([self.run_it(), self.starts()], [0, 2])

    def test_a_machine_lost_during_the_command_exits_75(self):
        self.fake('boat', BOAT)
        self.assertEqual(self.run_it(LOSE_MACHINE='1'), 75)

    def test_a_machine_in_use_is_not_shared(self):
        # The outer command runs a second linux-run while it holds its machine.
        inner = f'[ -n "$INNER" ] || INNER=1 /bin/bash "{SCRIPT}" "bun test" || exit'
        self.fake('boat', BOAT.replace("printf", f"{inner}; printf", 1))
        self.assertEqual([self.run_it(), self.starts()], [0, 2])

    def test_a_refused_start_is_retried(self):
        for code, refusal in REFUSALS.items():
            with self.subTest(code):
                shutil.rmtree(self.dir / '.cache', ignore_errors=True)
                (self.dir / 'refuse-once').touch()
                self.fake('boat', BOAT.replace('REFUSAL', refusal))
                self.assertEqual(self.run_it(), 0)
                self.assertFalse((self.dir / 'refuse-once').exists())

    def test_starts_that_stay_refused_exit_75(self):
        self.fake('boat', REFUSALS['limit_reached'])
        self.assertEqual(self.run_it(LINUX_RUN_WAITS='1'), 75)

    def test_any_other_refusal_exits_75(self):
        self.fake('boat', 'echo "not signed in" >&2\nexit 1\n')
        self.assertEqual(self.run_it(), 75)


if __name__ == '__main__':
    unittest.main()
