"""The shared T3 turn hooks answer each agent in its own format."""
from pathlib import Path
import json
import os
import shutil
import sqlite3
import subprocess
import tempfile
import unittest

HOOKS = Path(__file__).resolve().parents[1] / 'dotfiles/dot_agents/hooks'
OPEN_UNWATCHED = [{'url': 'https://github.com/o/r/pull/1', 'number': 1, 'state': 'open', 'watching': False}]
OPEN_WATCHED = [{'url': 'https://github.com/o/r/pull/1', 'number': 1, 'state': 'open', 'watching': True}]


class T3PrWatchTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        for name in ('t3-pr-watch.sh', 't3-pr-watch-guard.sh'):
            shutil.copy(HOOKS / f'executable_{name}', self.dir / name)
            (self.dir / name).chmod(0o755)
        # Stand-ins for the T3 CLI (serves the thread from thread.json) and gh (every PR still open).
        # A thread-N.json file, when present, answers the Nth show; sends are appended to sent.txt.
        self.t3 = self.dir / 't3'
        self.t3.write_text(f'#!/bin/sh\ncd {self.dir}\n'
                           'if [ "$2" = send ]; then echo "$4" >> sent.txt; exit 0; fi\n'
                           'n=$(($(cat shows 2>/dev/null || echo 0) + 1)); echo $n > shows\n'
                           '[ -f thread-$n.json ] && cat thread-$n.json || cat thread.json\n')
        self.t3.chmod(0o755)
        bin_dir = self.dir / 'bin'
        bin_dir.mkdir()
        (bin_dir / 'gh').write_text('#!/bin/sh\necho OPEN\n')
        (bin_dir / 'gh').chmod(0o755)
        # launchd stand-in: records each call instead of loading a real job.
        (bin_dir / 'launchctl').write_text(f'#!/bin/sh\necho "$*" >> {self.dir}/launchctl.txt\n')
        (bin_dir / 'launchctl').chmod(0o755)
        self.path = f'{bin_dir}:{os.environ["PATH"]}'

    def opened_device(self, tool_name='t3-code.device_open', *, thread='thread-1', physical=False, live=True):
        state = self.dir / '.t3/userdata'
        launcher = state / 'device/targets/t3-fixture/agent-device'
        launcher.parent.mkdir(parents=True, exist_ok=True)
        if live:
            launcher.touch()
        result = {'device': {'id': 'device-1', 'hostId': 'local', 'booted': True, 'physical': physical},
                  'agentDevice': {'command': str(launcher)}}
        if tool_name.startswith('mcp__'):
            result = {'structuredContent': result}
        with sqlite3.connect(state / 'statev2.sqlite') as db:
            db.execute('CREATE TABLE orchestration_v2_projection_turn_items '
                       '(thread_id, type, status, payload_json)')
            db.execute('INSERT INTO orchestration_v2_projection_turn_items VALUES (?, ?, ?, ?)',
                       (thread, 'dynamic_tool', 'completed', json.dumps({'toolName': tool_name, 'output': result})))

    def env(self, **extra):
        return {'PATH': self.path, 'HOME': str(self.dir), 'XDG_STATE_HOME': str(self.dir),
                'T3CODE_CLI_PATH': str(self.t3), **extra}

    def hook(self, payload, prs, *, thread_id='thread-1'):
        (self.dir / 'thread.json').write_text(json.dumps(
            {'thread': {'latestRunId': 'r1', 'settled': True, 'pullRequests': prs}}))
        out = subprocess.run([str(self.dir / 't3-pr-watch.sh')], input=json.dumps(payload), text=True,
                             capture_output=True, check=True,
                             env=self.env(T3CODE_THREAD_ID=thread_id)).stdout
        return json.loads(out) if out.strip() else None

    def test_stop_with_an_unwatched_pr_keeps_the_turn_going(self):
        claude = self.hook({'hook_event_name': 'Stop', 'stop_hook_active': False}, OPEN_UNWATCHED)
        self.assertEqual(claude['decision'], 'block')
        self.assertIn('https://github.com/o/r/pull/1', claude['reason'])
        agy = self.hook({'hookEventName': 'Stop', 'continuationActive': False, 'terminationReason': 'NO_TOOL_CALL'},
                        OPEN_UNWATCHED)
        self.assertEqual(agy['decision'], 'continue')
        self.assertIn('https://github.com/o/r/pull/1', agy['reason'])

    def test_stop_lets_the_turn_end(self):
        cases = {
            'already extended (Claude, Codex)': ({'hook_event_name': 'Stop', 'stop_hook_active': True}, OPEN_UNWATCHED),
            'already extended (Antigravity)': ({'hookEventName': 'Stop', 'continuationActive': False, 'executionNum': 1},
                                               OPEN_UNWATCHED),
            'cancelled by the user': ({'hookEventName': 'Stop', 'terminationReason': 'USER_CANCELED'}, OPEN_UNWATCHED),
            'every PR watched': ({'hook_event_name': 'Stop'}, OPEN_WATCHED),
        }
        for name, (payload, prs) in cases.items():
            with self.subTest(name):
                self.assertIsNone(self.hook(payload, prs))

    def test_stop_asks_about_a_simulator_even_without_a_pull_request(self):
        self.opened_device('mcp__t3-code__device_open')
        out = self.hook({'hook_event_name': 'Stop'}, [])
        self.assertEqual(out['decision'], 'block')
        self.assertIn('device_list', out['reason'])
        self.assertIn('"deviceId":"device-1"', out['reason'])
        self.assertIn('device_close', out['reason'])
        self.assertIn('shutdown: true', out['reason'])

    def test_stop_combines_both_checks_in_one_continuation(self):
        self.opened_device()
        out = self.hook({'hookEventName': 'Stop'}, OPEN_UNWATCHED)
        self.assertEqual(out['decision'], 'continue')
        self.assertIn('https://github.com/o/r/pull/1', out['reason'])
        self.assertIn('device_close', out['reason'])
        self.assertIsNone(self.hook({'hookEventName': 'Stop', 'executionNum': 1}, OPEN_UNWATCHED))

    def test_stop_resolves_codex_hook_session_to_its_t3_thread(self):
        self.opened_device()
        with sqlite3.connect(self.dir / '.t3/userdata/statev2.sqlite') as db:
            db.execute('CREATE TABLE orchestration_v2_projection_provider_threads (thread_id, payload_json)')
            db.execute('INSERT INTO orchestration_v2_projection_provider_threads VALUES (?, ?)',
                       ('thread-1', json.dumps({'nativeThreadRef': {'nativeId': 'codex-session'}})))
        out = self.hook({'hook_event_name': 'Stop', 'session_id': 'codex-session'}, [], thread_id='')
        self.assertIn('device_close', out['reason'])

    def test_stop_skips_other_threads_devices(self):
        self.opened_device(thread='thread-2')
        self.assertIsNone(self.hook({'hook_event_name': 'Stop'}, []))

    def test_stop_skips_physical_devices(self):
        self.opened_device(physical=True)
        self.assertIsNone(self.hook({'hook_event_name': 'Stop'}, []))

    def test_stop_skips_retired_device_sessions(self):
        self.opened_device(live=False)
        self.assertIsNone(self.hook({'hook_event_name': 'Stop'}, []))

    def test_prompt_submit_adds_context(self):
        out = self.hook({'hook_event_name': 'UserPromptSubmit'}, OPEN_UNWATCHED)
        self.assertEqual(out['hookSpecificOutput']['hookEventName'], 'UserPromptSubmit')
        self.assertIn('https://github.com/o/r/pull/1', out['hookSpecificOutput']['additionalContext'])

    def test_session_start_reminds_only_a_thread_with_open_prs(self):
        claude = self.hook({'hook_event_name': 'SessionStart', 'source': 'resume'}, OPEN_WATCHED)
        self.assertIn('list_thread_pull_requests', claude['hookSpecificOutput']['additionalContext'])
        agy = self.hook({'hookEventName': 'SessionStart'}, OPEN_WATCHED)
        self.assertIn('list_thread_pull_requests', agy['injectSteps'][0]['systemMessage']['systemMessage'])
        self.assertIsNone(self.hook({'hook_event_name': 'SessionStart'}, []))

    def test_stop_starts_the_guard_from_launchd_without_the_claude_session_marker(self):
        # T3 SIGKILLs a stopped Claude session's descendants and anything carrying T3CODE_CLAUDE_CLI.
        subprocess.run([str(self.dir / 't3-pr-watch.sh')], input=json.dumps({'hook_event_name': 'Stop'}),
                       text=True, capture_output=True, check=True,
                       env=self.env(T3CODE_THREAD_ID='thread-1', T3CODE_CLAUDE_CLI='session-marker'))
        calls = (self.dir / 'launchctl.txt').read_text()
        plist_path = self.dir / 't3-pr-watch-guard/thread-1.plist'
        self.assertIn(f'bootstrap gui/{os.getuid()} {plist_path}', calls)
        plist = json.loads(subprocess.run(['plutil', '-convert', 'json', '-o', '-', str(plist_path)],
                                          capture_output=True, text=True, check=True).stdout)
        self.assertEqual(plist['ProgramArguments'][1:], ['run', 'thread-1'])
        self.assertNotIn('T3CODE_CLAUDE_CLI', plist['EnvironmentVariables'])

    def test_guard_rearms_a_watch_dropped_while_idle(self):
        thread = {'latestRunId': 'r1', 'pullRequests': OPEN_WATCHED}
        (self.dir / 'thread-1.json').write_text(json.dumps({'thread': thread}))
        (self.dir / 'thread.json').write_text(json.dumps({'thread': {**thread, 'pullRequests': OPEN_UNWATCHED}}))
        subprocess.run([str(self.dir / 't3-pr-watch-guard.sh'), 'run', 'thread-1'], capture_output=True,
                       check=True, timeout=30, env=self.env(T3_PR_WATCH_GUARD_INTERVAL='0'))
        self.assertIn('watch_pull_request', (self.dir / 'sent.txt').read_text())


if __name__ == '__main__':
    unittest.main()
