"""Safety and cleanup policy tests for mac-maintenance."""
import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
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
            for name, path in [('b-clean', wt_clean), ('b-dirty', wt_dirty), ('b-env', wt_env), ('b-local', wt_local)]:
                subprocess.run(['git', '-C', str(owner), 'worktree', 'add', '-b', name, str(path)],
                               check=True, capture_output=True, env=env)
            (wt_dirty / 'untracked.txt').write_text('keep\n')
            (wt_env / '.env.local').write_text('SECRET=1\n')
            (wt_local / 'local.txt').write_text('commit\n')
            subprocess.run(['git', '-C', str(wt_local), 'add', '.'], check=True, capture_output=True, env=env)
            subprocess.run(['git', '-C', str(wt_local), 'commit', '-m', 'local'], check=True, capture_output=True, env=env)

            old = self.now - 10 * 86400
            for path in (wt_clean, wt_dirty, wt_env, wt_local):
                os.utime(path, (old, old))

            removed = maint.clean_idle_worktrees(
                root / 'home', self.now, other_ps='', open_files='', dry_run=False,
                roots=[root / 'home/.t3/worktrees'],
            )
            self.assertEqual(removed, [str(wt_clean)])
            self.assertFalse(wt_clean.exists())
            self.assertTrue(wt_dirty.exists())
            self.assertTrue(wt_env.exists())
            self.assertTrue(wt_local.exists())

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


if __name__ == '__main__':
    unittest.main()
