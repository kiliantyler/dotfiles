"""Safety and cleanup policy tests for mac-maintenance."""
import fcntl
import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
import signal
import sqlite3
import subprocess
import tempfile
import unittest
from unittest.mock import patch

SOURCE = Path(__file__).resolve().parents[1] / 'dotfiles/private_dot_local/bin/executable_mac-maintenance'
loader = importlib.machinery.SourceFileLoader('mac_maintenance', str(SOURCE))
spec = importlib.util.spec_from_loader('mac_maintenance', loader)
maint = importlib.util.module_from_spec(spec)
loader.exec_module(maint)


class MacMaintenanceTests(unittest.TestCase):
    def setUp(self):
        self.now = 1_800_000_000
        patch.object(maint, 'log').start()
        self.addCleanup(patch.stopall)

    def test_certificate_window_and_verified_replacement(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            talos = root / 'talos/clusterconfig/talosconfig'
            kube = root / 'kubernetes/kubeconfig'
            for path in (talos, kube):
                path.parent.mkdir(parents=True)
            context = {'endpoints': ['control'], 'nodes': ['worker'], 'ca': 'authority',
                       'crt': 'due', 'key': 'old'}
            talos.write_text(json.dumps({'context': 'local', 'contexts': {'local': context}}))
            cluster = {'server': 'https://cluster', 'certificate-authority-data': 'trust'}
            user = {'client-certificate-data': 'due', 'client-key-data': 'old'}
            kube.write_text(json.dumps({'clusters': [{'cluster': cluster}], 'users': [{'user': user}],
                                        'current-context': 'operator'}))
            original = [p.read_bytes() for p in (talos, kube)]

            def issue(args, **kwargs):
                target = Path(args[-1])
                if 'new' in args:
                    target.write_text(json.dumps({'contexts': {'generated': {
                        'ca': 'authority', 'crt': 'fresh', 'key': 'new'}}}))
                else:
                    self.assertEqual(json.loads(talos.read_text())['contexts']['local']['crt'], 'fresh')
                    target.write_text(json.dumps({'clusters': [{'cluster': cluster}], 'users': [
                        {'user': {'client-certificate-data': 'fresh', 'client-key-data': 'new'}}]}))

            with patch.object(maint, 'certificate_expiry', side_effect=lambda c: self.now + (30 if c == 'due' else 365) * 86400), \
                    patch.object(maint, 'read_config', side_effect=lambda p: json.loads(p.read_text())), \
                    patch.object(maint, 'run_cmd', side_effect=issue) as command, \
                    patch.object(maint, 'verify_client') as verify:
                self.assertEqual(maint.renew_clients(root, self.now, True), ['due', 'due'])
                command.assert_not_called()
                self.assertEqual([p.read_bytes() for p in (talos, kube)], original)
                verify.side_effect = [None, None, RuntimeError('offline')]
                self.assertEqual(maint.renew_clients(root, self.now, False), ['renewed', 'failed'])
                self.assertEqual(kube.read_bytes(), original[1])
                self.assertEqual(json.loads(talos.read_text())['contexts']['local'],
                                 dict(context, crt='fresh', key='new'))
                verify.side_effect = None
                self.assertEqual(maint.renew_clients(root, self.now, False), ['current', 'renewed'])
                self.assertEqual(json.loads(kube.read_text())['current-context'], 'operator')
                self.assertEqual(kube.stat().st_mode & 0o777, 0o600)
                self.assertEqual(maint.renew_clients(root, self.now, False), ['current', 'current'])
                self.assertEqual(command.call_count, 3)

    def test_healthy_clients_skip_checks_until_monthly_or_the_renewal_window(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state = root / 'schedule.json'
            talos = root / 'talos/clusterconfig/talosconfig'
            kube = root / 'kubernetes/kubeconfig'
            for path in (talos, kube):
                path.parent.mkdir(parents=True)
                path.touch()
            configs = {talos: {'context': 'local', 'contexts': {'local': {'crt': 365}}},
                       kube: {'users': [{'user': {'client-certificate-data': 45}}]}}
            def check(day):
                return maint.renew_clients(root, self.now + day * 86400, False, state)
            with patch.object(maint, 'read_config', side_effect=configs.get) as read, \
                    patch.object(maint, 'certificate_expiry', side_effect=lambda days: self.now + days * 86400):
                self.assertEqual(check(0), ['current', 'current'])
                read.reset_mock()
                self.assertEqual(check(14), [])
                read.assert_not_called()
                read.side_effect = OSError('unavailable')
                self.assertEqual(check(15), ['failed', 'failed'])
                read.side_effect = configs.get
                configs[kube]['users'][0]['user']['client-certificate-data'] = 365
                self.assertEqual(check(16), ['current', 'current'])
                self.assertEqual(check(45), [])
                self.assertEqual(check(46), ['current', 'current'])

    def agent_device_fixture(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.state = self.home / '.agent-device'
        self.state.mkdir()
        self.record = self.state / 'daemon.json'
        self.record.write_text(json.dumps({'ownership': 'detached', 'pid': 43210, 'port': 52900}))
        self.old = self.now - 2 * 86400
        os.utime(self.record, (self.old, self.old))
        for name in ('sessions', 'logs', 'device-claims'):
            path = self.state / name / 'nested' / 'entry'
            path.parent.mkdir(parents=True)
            path.touch()
            for item in (path, path.parent, path.parent.parent):
                os.utime(item, (self.old, self.old))
        self.daemon = (f'43210 1 {os.getuid()} Thu Dec 17 22:00:49 2026 '
                       '/bin/node /tools/agent-device/dist/src/internal/daemon.js')
        self.kill = patch.object(os, 'kill').start()

    def run_agent_device_maintenance(self, *args):
        self.agent_device_fixture()
        for name in ('clean_simulators', 'clean_temp_and_caches', 'clean_idle_worktrees',
                     'clean_docker', 'maybe_reclaim_snapshots'):
            patch.object(maint, name, return_value=[]).start()
        patch.object(maint, 'free_disk_bytes', return_value=200 * 1024**3).start()
        patch.object(maint, 'current_user_open_files', return_value='').start()
        patch.object(maint, 'ancestor_pids', return_value=set()).start()
        patch.object(maint, 'run_cmd', return_value=subprocess.CompletedProcess(
            ['ps'], 0, stdout=self.daemon + '\n')).start()
        patch.object(Path, 'home', return_value=self.home).start()
        patch.object(maint.time, 'time', return_value=self.now).start()
        with patch('sys.argv', ['mac-maintenance', *args]):
            maint.main()
        return json.loads(maint.log.call_args.args[0])

    def test_idle_agent_device_shutdown(self):
        summary = self.run_agent_device_maintenance()
        self.kill.assert_called_once_with(43210, signal.SIGTERM)
        self.assertEqual(summary['agentDeviceSignaled'], [43210])

    def test_agent_device_dry_run_reports_without_signaling(self):
        summary = self.run_agent_device_maintenance('--dry-run')
        self.kill.assert_not_called()
        self.assertEqual(summary['agentDeviceCandidates'], [43210])

    def test_agent_device_skips_managed_or_busy_processes(self):
        self.agent_device_fixture()
        cases = [
            (self.daemon.replace('43210 1 ', '43210 742 '), ''),
            (self.daemon + ' --simlock-home=/pool', ''),
            (self.daemon.replace('/bin/node', '/bin/echo'), ''),
            (self.daemon + '\nxcodebuild -derivedDataPath /tmp/AgentDeviceRunner-owner-43210-build', ''),
            (self.daemon, '{"daemonPid":43210}'),
            (self.daemon, str(self.state)),
            (self.daemon, '127.0.0.1:52900'),
            (self.daemon, None),
        ]
        for processes, active in cases:
            with self.subTest(processes=processes, active=active), \
                 patch.object(maint, 'other_process_args', return_value=processes):
                self.assertEqual(maint.clean_idle_agent_device_daemons(
                    self.home, self.now, processes, active), [])
                self.kill.assert_not_called()

    def test_agent_device_requires_matching_detached_registration(self):
        self.agent_device_fixture()
        info = json.loads(self.record.read_text())
        with patch.object(maint, 'other_process_args', return_value=self.daemon):
            for change in ({'ownership': 'embedded'}, {'pid': 1}, {'pid': 43211},
                           {'stateDir': '/other'}, {'processStartTime': 'posix:1000'}):
                with self.subTest(change=change):
                    self.record.write_text(json.dumps({**info, **change}))
                    os.utime(self.record, (self.old, self.old))
                    self.assertEqual(maint.clean_idle_agent_device_daemons(
                        self.home, self.now, self.daemon, ''), [])
                    self.kill.assert_not_called()

    def test_agent_device_keeps_recent_nested_activity(self):
        self.agent_device_fixture()
        with patch.object(maint, 'other_process_args', return_value=self.daemon):
            for name in ('sessions', 'logs', 'device-claims'):
                with self.subTest(name=name):
                    path = self.state / name / 'nested' / 'entry'
                    recent = self.now - 86400
                    os.utime(path, (recent, recent))
                    self.assertEqual(maint.clean_idle_agent_device_daemons(
                        self.home, self.now, self.daemon, ''), [])
                    self.kill.assert_not_called()
                    os.utime(path, (self.old, self.old))

    def test_agent_device_rechecks_process_lifetime_before_signaling(self):
        self.agent_device_fixture()
        replacement = self.daemon.replace('22:00:49', '22:01:00')
        with patch.object(maint, 'other_process_args', return_value=replacement):
            self.assertEqual(maint.clean_idle_agent_device_daemons(
                self.home, self.now, self.daemon, ''), [])
        self.kill.assert_not_called()

    def test_simulator_cleanup_respects_state_age_size_and_activity(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            dev_root = home / 'Library/Developer/CoreSimulator/Devices'
            dev_root.mkdir(parents=True)
            devices = [
                ('UDID-OLD-TICKET', 'Talaria TAL-1234 XCTest', 'Shutdown', 5, 500 * 1024**2),
                ('UDID-NEW-TICKET', 'Talaria TAL-9999 XCTest', 'Shutdown', 1, 500 * 1024**2),
                ('UDID-ACTIVE-TICKET', 'GTA-42 factory iPhone', 'Shutdown', 5, 500 * 1024**2),
                ('UDID-BLOATED-REUSABLE', 'iPhone Duo', 'Shutdown', 1, 3 * 1024**3),
                ('UDID-SMALL-REUSABLE', 'iOS Test 1', 'Shutdown', 10, 100 * 1024**2),
                ('UDID-BOOTED', 'iPhone 18 Pro', 'Booted', 10, 5 * 1024**3),
            ]
            sizes = {}
            for udid, _, _, age_days, size in devices:
                d = dev_root / udid
                d.mkdir()
                mtime = self.now - age_days * 86400
                os.utime(d, (mtime, mtime))
                sizes[str(d)] = size

            sim_payload = json.dumps({
                'devices': {
                    'com.apple.CoreSimulator.SimRuntime.iOS-27-1': [
                        {'udid': u, 'name': n, 'state': s} for u, n, s, _, _ in devices
                    ]
                }
            })
            calls = []

            def fake_run(args, timeout=60, check=False):
                calls.append(args)
                if args[:4] == ['/usr/bin/xcrun', 'simctl', 'list', 'devices']:
                    return subprocess.CompletedProcess(args, 0, stdout=sim_payload, stderr='')
                return subprocess.CompletedProcess(args, 0, stdout='', stderr='')

            with patch.object(maint, 'run_cmd', side_effect=fake_run), \
                 patch.object(maint, 'dir_size_bytes', side_effect=lambda p: sizes[str(p)]):
                actions = maint.clean_simulators(
                    home, self.now,
                    other_ps='xcodebuild id=UDID-ACTIVE-TICKET',
                    open_files='',
                    active_text='',
                    dry_run=False,
                )

            self.assertEqual(
                actions,
                [
                    ('sim_delete', 'UDID-OLD-TICKET', 'Talaria TAL-1234 XCTest'),
                    ('sim_erase', 'UDID-BLOATED-REUSABLE', 'iPhone Duo', 3.0),
                ],
            )
            self.assertIn(['/usr/bin/xcrun', 'simctl', 'delete', 'UDID-OLD-TICKET'], calls)
            self.assertIn(['/usr/bin/xcrun', 'simctl', 'erase', 'UDID-BLOATED-REUSABLE'], calls)

    def test_worktree_cleanup_removes_only_clean_pushed_safe_idle_worktrees(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            origin = root / 'origin.git'
            owner = root / 'repo'
            wt_root = root / 'home/.t3/worktrees/proj'
            wt_root.mkdir(parents=True)
            env = {**os.environ, 'GIT_AUTHOR_NAME': 'Test', 'GIT_AUTHOR_EMAIL': 't@example.test',
                   'GIT_COMMITTER_NAME': 'Test', 'GIT_COMMITTER_EMAIL': 't@example.test'}
            subprocess.run(['git', 'init', '--bare', str(origin)], check=True, capture_output=True)
            subprocess.run(['git', 'clone', str(origin), str(owner)], check=True, capture_output=True)
            (owner / 'README.md').write_text('hi\n')
            subprocess.run(['git', '-C', str(owner), 'add', '.'], check=True, capture_output=True, env=env)
            subprocess.run(['git', '-C', str(owner), 'commit', '-m', 'init'], check=True, capture_output=True, env=env)
            subprocess.run(['git', '-C', str(owner), 'push', '-u', 'origin', 'HEAD'], check=True, capture_output=True, env=env)

            wt_clean = wt_root / 'clean-pushed'
            wt_dirty = wt_root / 'dirty-pushed'
            wt_env = wt_root / 'has-env'
            wt_local = wt_root / 'unpushed-local'
            wt_forge = wt_root / 'active-forge-job'
            for name, path in [('b-clean', wt_clean), ('b-dirty', wt_dirty), ('b-env', wt_env), ('b-local', wt_local),
                               ('b-forge', wt_forge)]:
                subprocess.run(['git', '-C', str(owner), 'worktree', 'add', '-b', name, str(path)],
                               check=True, capture_output=True, env=env)
            (wt_dirty / 'untracked.txt').write_text('keep\n')
            (wt_env / '.env.local').write_text('SECRET=1\n')
            (wt_local / 'local.txt').write_text('commit\n')
            subprocess.run(['git', '-C', str(wt_local), 'add', '.'], check=True, capture_output=True, env=env)
            subprocess.run(['git', '-C', str(wt_local), 'commit', '-m', 'local'], check=True, capture_output=True, env=env)

            old = self.now - 10 * 86400
            for path in (wt_clean, wt_dirty, wt_env, wt_local, wt_forge):
                os.utime(path, (old, old))

            forge_db = root / 'home' / maint.FORGE_DB
            forge_db.parent.mkdir(parents=True)
            con = sqlite3.connect(forge_db)
            con.execute('CREATE TABLE jobs (id TEXT, state TEXT, data TEXT)')
            con.executemany('INSERT INTO jobs VALUES (?, ?, ?)', [
                ('unlaunched', 'queued', json.dumps({})),
                ('null-thread', 'queued', json.dumps({'thread': None})),
                ('active', 'running', json.dumps({'thread': {'worktreePath': str(wt_forge)}})),
                ('finished', 'complete', json.dumps({'thread': {'worktreePath': str(wt_clean)}})),
            ])
            con.commit()
            con.close()

            removed = maint.clean_idle_worktrees(
                root / 'home', self.now, other_ps='', open_files='', dry_run=False,
                roots=[root / 'home/.t3/worktrees'],
            )
            self.assertEqual(removed, [str(wt_clean)])
            self.assertFalse(wt_clean.exists())
            self.assertTrue(wt_dirty.exists())
            self.assertTrue(wt_env.exists())
            self.assertTrue(wt_local.exists())
            self.assertTrue(wt_forge.exists())

    def test_snapshot_reclamation_requires_low_disk_and_verified_remote_backup(self):
        snaps_out = (
            'Snapshots for disk3s5 (2 found)\n'
            '|\n'
            '+-- 11111111-1111-1111-1111-111111111111\n'
            '|   Name:        com.apple.TimeMachine.2026-12-08-120000.local\n'
            '+-- 22222222-2222-2222-2222-222222222222\n'
            '|   Name:        com.apple.TimeMachine.2026-12-10-120000.local\n'
        )
        calls = []

        def fake_run(args, timeout=60, check=False):
            calls.append(args)
            if args[:3] == ['/usr/sbin/diskutil', 'apfs', 'listSnapshots']:
                return subprocess.CompletedProcess(args, 0, stdout=snaps_out, stderr='')
            return subprocess.CompletedProcess(args, 0, stdout='', stderr='')

        with patch.object(maint, 'run_cmd', side_effect=fake_run), \
             patch.object(maint, '_verified_remote_backup_timestamp', return_value='2026-12-09-143217'):
            self.assertEqual(maint.maybe_reclaim_snapshots(Path('/tmp'), 200 * 1024**3), [])
            deleted = maint.maybe_reclaim_snapshots(Path('/tmp'), 80 * 1024**3)
            self.assertEqual(deleted, [('11111111-1111-1111-1111-111111111111', 'com.apple.TimeMachine.2026-12-08-120000.local')])
            self.assertTrue(any('11111111-1111-1111-1111-111111111111' in c for c in calls))
            self.assertFalse(any('22222222-2222-2222-2222-222222222222' in c for c in calls))

    def test_uv_cleanup_defers_while_locked_and_resumes_when_idle(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            commands = []

            def run(cmd, **kwargs):
                commands.append(cmd)
                return subprocess.CompletedProcess(cmd, 0, str(home) + '\n', '')

            with patch.object(maint.shutil, 'which', side_effect=lambda tool: tool == 'uv'), \
                    patch.object(maint, 'run_cmd', side_effect=run):
                with (home / '.lock').open('w') as lock:
                    fcntl.flock(lock, fcntl.LOCK_SH)
                    maint.clean_temp_and_caches(home, self.now, '', '', include_system_tmp=False)
                    self.assertNotIn(['uv', 'cache', 'clean'], commands)
                maint.clean_temp_and_caches(home, self.now, '', '', include_system_tmp=False)
                self.assertEqual(commands.count(['uv', 'cache', 'clean']), 1)

    def test_package_timeout_does_not_abort_remaining_maintenance(self):
        with tempfile.TemporaryDirectory() as tmp:
            def run(cmd, **kwargs):
                if cmd[0] == 'npm':
                    return subprocess.CompletedProcess(cmd, 0, '', '')
                if cmd == ['uv', 'cache', 'dir']:
                    return subprocess.CompletedProcess(cmd, 0, tmp, '')
                raise subprocess.TimeoutExpired(cmd, 180)

            with patch.object(maint.shutil, 'which', return_value=True), \
                    patch.object(maint, 'run_cmd', side_effect=run) as command:
                self.assertEqual(maint.clean_temp_and_caches(
                    Path(tmp), self.now, '', '', include_system_tmp=False), [])
                cmds = [c.args[0] for c in command.call_args_list]
                self.assertIn(['npm', 'cache', 'clean', '--force'], cmds)
                self.assertIn(['uv', 'cache', 'clean'], cmds)
                self.assertEqual(cmds[-1], ['mise', 'prune', '--yes'])
                self.assertGreaterEqual(sum('timed out' in c.args[0] for c in maint.log.call_args_list), 3)

    def test_dry_run_never_mutates_stale_scratch(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            stale = home / '.t3/scratch/2026-10-01-old'
            stale.mkdir(parents=True)
            old = self.now - 30 * 86400
            os.utime(stale, (old, old))
            with patch.object(maint, 'run_cmd', return_value=subprocess.CompletedProcess([], 1, '', '')):
                removed = maint.clean_temp_and_caches(
                    home, self.now, other_ps='', open_files='', dry_run=True, include_system_tmp=False,
                )
            self.assertIn(str(stale), removed)
            self.assertTrue(stale.exists())

    def test_cowtail_alert_targets_actions_api_items(self):
        urls = []

        class FakeResp:
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def read(self): return b'{"ok":true}'

        def fake_urlopen(req, timeout=10):
            urls.append(req.full_url)
            return FakeResp()

        with patch.object(maint.urllib.request, 'urlopen', side_effect=fake_urlopen):
            self.assertTrue(maint.send_alert({'COWTAIL_URL': 'https://cowtail.example', 'COWTAIL_TOKEN': 'tok'}, 'low-disk', 't', 'b'))
            self.assertTrue(maint.send_alert({'COWTAIL_URL': 'https://cowtail.example/actions', 'COWTAIL_TOKEN': 'tok'}, 'low-disk', 't', 'b'))
        self.assertEqual(urls, [
            'https://cowtail.example/actions/api/items',
            'https://cowtail.example/actions/api/items',
        ])

    def test_docker_cleanup_prunes_only_when_idle_and_zero_containers(self):
        calls = []

        def fake_run(cmd, timeout=60, check=False):
            calls.append(cmd)
            if cmd == ['docker', 'ps', '-aq']:
                return subprocess.CompletedProcess(cmd, 0, stdout=container_out, stderr='')
            return subprocess.CompletedProcess(cmd, 0, stdout='', stderr='')

        with patch.object(maint.shutil, 'which', return_value='/usr/local/bin/docker'), \
                patch.object(maint, 'run_cmd', side_effect=fake_run):
            container_out = 'abc123\n'
            self.assertFalse(maint.clean_docker(other_ps='', dry_run=False))
            container_out = ''
            self.assertFalse(maint.clean_docker(other_ps='docker build .', dry_run=False))
            self.assertTrue(maint.clean_docker(other_ps='', dry_run=False))
        self.assertIn(['docker', 'builder', 'prune', '--all', '--force'], calls)
        self.assertIn(['docker', 'image', 'prune', '--all', '--force'], calls)

    def test_agent_tmp_patterns_vitest_and_patch_guard(self):
        for name in ('xen104-0a6c', 'x418-44e56', 'xen381-dev-1797709043', 'XEN-403-devapps.Y84wi3', 'tal3288.hlXuZB3e', 'cow7-phone'):
            self.assertIsNotNone(maint.PRIVATE_TMP_AGENT_RE.match(name), name)
        self.assertIsNone(maint.PRIVATE_TMP_AGENT_RE.match('com.apple.launchd.abc'))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with_patch = root / 'xen364-ca646758'
            with_patch.mkdir()
            (with_patch / 'fix.patch').write_text('diff\n')
            self.assertTrue(maint._dir_has_preserved_patch_or_dirty_git(with_patch))

            vitest = root / 'vrquJO0Z44mlRpwE3vfiC'
            (vitest / 'client').mkdir(parents=True)
            self.assertTrue(maint._is_vitest_cache_dir(vitest))
            (vitest / 'extra').mkdir()
            self.assertFalse(maint._is_vitest_cache_dir(vitest))

    def test_settled_worktree_uses_24h_cutoff_and_active_t3_run_is_protected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            origin = root / 'origin.git'
            owner = root / 'repo'
            wt_root = root / 'home/.t3/worktrees/proj'
            wt_root.mkdir(parents=True)
            env = {**os.environ, 'GIT_AUTHOR_NAME': 'Test', 'GIT_AUTHOR_EMAIL': 't@example.test',
                   'GIT_COMMITTER_NAME': 'Test', 'GIT_COMMITTER_EMAIL': 't@example.test'}
            subprocess.run(['git', 'init', '--bare', str(origin)], check=True, capture_output=True)
            subprocess.run(['git', 'clone', str(origin), str(owner)], check=True, capture_output=True)
            (owner / 'README.md').write_text('hi\n')
            subprocess.run(['git', '-C', str(owner), 'add', '.'], check=True, capture_output=True, env=env)
            subprocess.run(['git', '-C', str(owner), 'commit', '-m', 'init'], check=True, capture_output=True, env=env)
            subprocess.run(['git', '-C', str(owner), 'push', '-u', 'origin', 'HEAD'], check=True, capture_output=True, env=env)

            wt_settled = wt_root / 'settled-2d'
            wt_unsettled = wt_root / 'unsettled-2d'
            wt_active = wt_root / 'active-10d'
            for name, path in [('b-s', wt_settled), ('b-u', wt_unsettled), ('b-a', wt_active)]:
                subprocess.run(['git', '-C', str(owner), 'worktree', 'add', '-b', name, str(path)],
                               check=True, capture_output=True, env=env)
            two_days = self.now - 2 * 86400
            ten_days = self.now - 10 * 86400
            os.utime(wt_settled, (two_days, two_days))
            os.utime(wt_unsettled, (two_days, two_days))
            os.utime(wt_active, (ten_days, ten_days))

            with patch.object(maint, 't3_worktree_states', return_value=(
                {os.path.realpath(wt_active)},
                {os.path.realpath(wt_settled)},
            )):
                removed = maint.clean_idle_worktrees(
                    root / 'home', self.now, other_ps='', open_files='', dry_run=False,
                    roots=[root / 'home/.t3/worktrees'],
                )
            self.assertEqual(removed, [str(wt_settled)])
            self.assertFalse(wt_settled.exists())
            self.assertTrue(wt_unsettled.exists())
            self.assertTrue(wt_active.exists())

    def test_remote_backup_verification_mounts_via_latestbackup_when_needed(self):
        calls = []

        def fake_run(cmd, timeout=60, check=False):
            calls.append(cmd)
            if cmd == ['/usr/bin/tmutil', 'status']:
                return subprocess.CompletedProcess(cmd, 0, stdout='Running = 0;\n', stderr='')
            return subprocess.CompletedProcess(cmd, 0, stdout='/Volumes/.timemachine/...', stderr='')

        with patch.object(maint, 'run_cmd', side_effect=fake_run), \
                patch.object(maint, '_scan_mounted_remote_backup_timestamp', side_effect=[None, '2026-12-22-040000']):
            ts = maint._verified_remote_backup_timestamp(Path('/Users/test'))
        self.assertEqual(ts, '2026-12-22-040000')
        self.assertIn(['/usr/bin/tmutil', 'latestbackup'], calls)

    def test_antigravity_brain_scratch_cleanup_keeps_artifacts_and_recent_dirs(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            brain = home / '.t3/userdata/providers/antigravity/prof/antigravity-acp/brain'
            old_conv = brain / 'old-conv'
            new_conv = brain / 'new-conv'
            (old_conv / 'scratch').mkdir(parents=True)
            (old_conv / 'notes.md').write_text('keep\n')
            (new_conv / 'scratch').mkdir(parents=True)
            old_t = self.now - 10 * 86400
            os.utime(old_conv / 'scratch', (old_t, old_t))
            os.utime(new_conv / 'scratch', (self.now - 3600, self.now - 3600))
            with patch.object(maint.shutil, 'which', return_value=None):
                removed = maint.clean_temp_and_caches(
                    home, self.now, other_ps='', open_files='', dry_run=False, include_system_tmp=False,
                )
            self.assertEqual(removed, [str(old_conv / 'scratch')])
            self.assertFalse((old_conv / 'scratch').exists())
            self.assertTrue((old_conv / 'notes.md').exists())
            self.assertTrue((new_conv / 'scratch').exists())


if __name__ == '__main__':
    unittest.main()
