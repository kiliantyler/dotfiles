"""Recovery policy at the operating-system command and signal boundary."""
import importlib.util
from pathlib import Path
import signal
import subprocess
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

SIMULATOR_LOGD = ('/Library/Developer/CoreSimulator/Volumes/iOS_24A434/Library/Developer/CoreSimulator/'
                  'Profiles/Runtimes/iOS 27.0.simruntime/Contents/Resources/RuntimeRoot/usr/libexec/logd')

SOURCE = Path(__file__).resolve().parents[1] / 'dotfiles/.chezmoitemplates/fseventsd-watchdog.py'
spec = importlib.util.spec_from_file_location('watchdog', SOURCE)
watchdog = importlib.util.module_from_spec(spec)
spec.loader.exec_module(watchdog)


class WatchdogTests(unittest.TestCase):
    def setUp(self):
        self.pid = 12345
        self.bzserv_pid = 23456
        self.bzserv_installed = True
        self.size = '2G'
        self.identity = '0 ' + watchdog.DAEMON + '\n'
        self.bzserv_identity = '0 ' + watchdog.BZSERV_DAEMON + '\n'
        self.perf_pid = 34567
        self.cpu_times = {}
        self.swap_summary = 'total = 3072.00M  used = 1500.00M  free = 1572.00M  (encrypted)\n'
        self.free_bytes = 250 * 1024**3
        self.swapouts = 0  # pages
        self.now = 1000
        self.processes = {501: '0 /usr/libexec/logd'}
        self.sizes = {self.perf_pid: '17M'}
        self.run = patch.object(watchdog.subprocess, 'run', side_effect=self.command).start()
        self.kill = patch.object(watchdog.os, 'kill').start()
        patch.object(watchdog.time, 'monotonic', side_effect=lambda: self.now).start()
        patch.object(watchdog.os, 'statvfs', side_effect=lambda _: SimpleNamespace(f_bavail=self.free_bytes // 4096, f_frsize=4096)).start()
        patch.object(watchdog, 'log').start()
        self.addCleanup(patch.stopall)
        self.guard = watchdog.Watchdog(alerts_env_path='/nonexistent/mac-alerts.env')

    def command(self, args, **kwargs):
        self.assertTrue(kwargs['check'])
        self.assertEqual(kwargs['timeout'], 30)
        if args[0] == '/bin/launchctl':
            service = args[2]
            if service == 'system/com.backblaze.bzserv':
                if not self.bzserv_installed:
                    raise subprocess.CalledProcessError(113, args)
                text = f'system/com.backblaze.bzserv = {{\n\tpid = {self.bzserv_pid}\n}}\n'
            elif service == 'system/com.apple.PerfPowerServices':
                text = f'system/com.apple.PerfPowerServices = {{\n\tpid = {self.perf_pid}\n}}\n'
            else:
                text = f'system/com.apple.fseventsd = {{\n\tpid = {self.pid}\n}}\n'
        elif args[0] == '/usr/bin/vmmap':
            size = self.sizes.get(int(args[2]), self.size)
            text = f'Physical footprint: {size}\nPhysical footprint (peak): 99G\n'
        elif args[0] == '/usr/bin/vm_stat':
            text = (f'Mach Virtual Memory Statistics: (page size of 16384 bytes)\nSwapins:  5.\n'
                    f'Swapouts:  {self.swapouts}.\n')
        elif args[0] == '/usr/sbin/sysctl':
            text = self.swap_summary
        elif args[:2] == ('/bin/ps', '-Ao'):
            # A (comm, command) pair answers by the field asked for: comm is the executable, command adds arguments.
            field = 1 if args[2].endswith('command=') else 0
            text = ''.join(f'{pid:>6} {identity[field] if isinstance(identity, tuple) else identity}\n'
                           for pid, identity in self.processes.items())
        elif args[0] == '/bin/ps' and args[-1] == 'time=':
            text = self.cpu_times.get(int(args[2]), '0:00.00') + '\n'
        elif args[0] == '/bin/ps':
            pid = int(args[2])
            text = {self.bzserv_pid: self.bzserv_identity,
                    self.perf_pid: '0 ' + watchdog.PERFPOWER_DAEMON + '\n'}.get(pid, self.identity)
        else:
            self.fail(f'unexpected command: {args}')
        return subprocess.CompletedProcess(args, 0, stdout=text)

    def test_sustained_limit_signals_current_daemon_once(self):
        self.guard.poll()
        self.kill.assert_not_called()
        self.guard.poll()
        self.kill.assert_called_once_with(self.pid, signal.SIGTERM)
        self.now += 10000
        self.guard.poll()
        self.kill.assert_called_once()

    def test_low_measurement_and_new_pid_require_fresh_confirmation(self):
        self.guard.poll()
        self.size = '2047M'
        self.guard.poll()
        self.size = '2G'
        self.guard.poll()
        self.kill.assert_not_called()
        self.pid += 1
        self.guard.poll()
        self.kill.assert_not_called()
        self.guard.poll()
        self.kill.assert_called_once_with(self.pid, signal.SIGTERM)

    def test_replacement_cannot_be_restarted_during_cooldown(self):
        self.guard.poll()
        self.guard.poll()
        self.pid += 1
        self.now += 60
        self.guard.poll()
        self.guard.poll()
        self.kill.assert_called_once()
        self.now += 540
        self.guard.poll()
        self.assertEqual(self.kill.call_args_list[-1].args, (self.pid, signal.SIGTERM))
        self.assertEqual(self.kill.call_count, 2)

    def test_stale_pid_or_wrong_identity_cannot_be_signalled(self):
        for identity in ['501 ' + watchdog.DAEMON, '0 /usr/bin/other-process']:
            with self.subTest(identity=identity):
                self.guard = watchdog.Watchdog(alerts_env_path='/nonexistent/mac-alerts.env')
                self.identity = identity
                self.guard.poll()
                with self.assertRaisesRegex(ValueError, 'identity changed'):
                    self.guard.poll()
                self.kill.assert_not_called()
        self.identity = '0 ' + watchdog.DAEMON
        self.guard = watchdog.Watchdog(alerts_env_path='/nonexistent/mac-alerts.env')
        self.guard.poll()
        original = self.command
        def changed_pid(args, **kwargs):
            if args[0] == '/bin/ps':
                self.pid += 1
            return original(args, **kwargs)
        self.run.side_effect = changed_pid
        with self.assertRaisesRegex(ValueError, 'identity changed'):
            self.guard.poll()
        self.kill.assert_not_called()

    def test_measurement_units_and_invalid_output(self):
        for text, expected in [('19.5M', 19.5 * 1024**2), ('2097152K', 2 * 1024**3),
                               ('2G', 2 * 1024**3), ('0.01T', .01 * 1024**4),
                               ('2048B', 2048)]:
            with self.subTest(text=text):
                self.size = text
                self.assertEqual(watchdog.footprint(self.pid), expected)
        for text in ['unknown', '-1G', 'NaN', '1P', '2G garbage']:
            with self.subTest(text=text):
                self.size = text
                with self.assertRaises(ValueError):
                    watchdog.footprint(self.pid)
        for text, expected in [('507:59.46', 30479.46), ('12:03:04.50', 43384.5), ('1-02:03:04', 93784)]:
            with self.subTest(text=text):
                self.cpu_times[self.pid] = text
                self.assertAlmostEqual(watchdog.cpu_seconds(self.pid), expected)
        for text in ['', 'unknown', '59.46', '1:2:3:4']:
            with self.subTest(text=text):
                self.cpu_times[self.pid] = text
                with self.assertRaises(ValueError):
                    watchdog.cpu_seconds(self.pid)
        self.kill.assert_not_called()

    def test_perfpowerservices_is_signalled_once_cpu_stays_high_for_five_checks(self):
        guard, used = self.guard.perfpowerservices, 0.0
        def check(share):  # one 60-second check at `share` of a core
            nonlocal used
            self.now += 60
            used += 60 * share
            self.cpu_times[self.perf_pid] = f'{int(used // 60)}:{used % 60:05.2f}'
            guard.poll()
        for share in [1.8, 1.8, 1.8, 1.8, 0.4, 1.8, 1.8, 1.8, 1.8]:  # first is the baseline; 0.4 resets the run
            check(share)
        self.kill.assert_not_called()
        check(1.8)
        self.kill.assert_called_once_with(self.perf_pid, signal.SIGTERM)

    def test_bzserv_sustained_limit_signals_once_and_absent_is_noop(self):
        self.sizes[self.bzserv_pid] = '25G'
        self.guard.poll_bzserv()
        self.kill.assert_not_called()
        self.guard.poll_bzserv()
        self.kill.assert_called_once_with(self.bzserv_pid, signal.SIGTERM)
        self.bzserv_installed = False
        self.guard.poll_bzserv()
        self.assertEqual(self.guard.bzserv.over_limit, 0)
        self.kill.assert_called_once()

    def test_simulator_logd_over_limit_twice_is_signalled(self):
        leaking, exiting, small = 4242, 4243, 4244
        self.processes.update({leaking: '501 ' + SIMULATOR_LOGD, exiting: '501 ' + SIMULATOR_LOGD,
                               small: '501 ' + SIMULATOR_LOGD})
        self.sizes = {501: '78G', leaking: '78G', exiting: 'unknown', small: '2047M'}
        self.guard.poll_simulators()
        self.kill.assert_not_called()
        self.guard.poll_simulators()
        self.kill.assert_called_once_with(leaking, signal.SIGTERM)

    def test_t3_device_hub_is_found_by_its_script_and_signalled_over_limit_twice(self):
        app = '/Applications/T3 Code (Nightly).app/Contents/MacOS/T3 Code (Nightly)'
        hub, other = 5151, 5152
        self.processes.update({
            hub: (f'501 {app}', f'501 {app} /Users/me/.t3/tools/expo-device-hub/0.26.1/node_modules/expo-device-hub/'
                                'dist/server/cli.mjs --port 52049 --host 127.0.0.1 --require-token'),
            other: (f'501 {app}', f'501 {app} /Users/me/.t3/tools/agent-device/0.22.0/node_modules/agent-device/dist/'
                                  'src/internal/daemon.js')})
        self.sizes.update({hub: '5.1G', other: '5.1G'})
        self.guard.device_hub.poll()
        self.kill.assert_not_called()
        self.guard.device_hub.poll()
        self.kill.assert_called_once_with(hub, signal.SIGTERM)

    def test_reused_simulator_logd_pid_is_not_signalled(self):
        self.processes[4242] = '501 ' + SIMULATOR_LOGD
        self.sizes[4242] = '3G'
        self.guard.poll_simulators()
        original = self.command
        def reused(args, **kwargs):
            result = original(args, **kwargs)
            if args[0] == '/usr/bin/vmmap':  # the PID is reused right after it was measured
                self.processes[4242] = '501 /usr/bin/other-process'
            return result
        self.run.side_effect = reused
        self.guard.poll_simulators()
        self.kill.assert_not_called()

    def test_resource_alerts_require_two_checks_and_respect_cooldown(self):
        with tempfile.TemporaryDirectory() as tmp:
            env_file = Path(tmp) / 'mac-alerts.env'
            env_file.write_text('COWTAIL_URL=https://cowtail.example.test\nCOWTAIL_TOKEN=tok-123\n')
            guard = watchdog.Watchdog(alerts_env_path=str(env_file))
            self.free_bytes = 50 * 1024**3
            self.swap_summary = 'total = 8192.00M  used = 7168.00M  free = 1024.00M  (encrypted)\n'
            def check(swapout_mib):  # one 60-second check that wrote this much to swap
                self.now += 60
                self.swapouts += swapout_mib * 1024**2 // 16384
                guard.poll_resources()
            with patch.object(watchdog, 'post_cowtail_alert') as post:
                for _ in range(3):
                    check(0)  # swap in use, but nothing written to it: no swapping alert
                self.assertEqual([c.args[2] for c in post.call_args_list], ['Mac low disk: 50.0 GiB free'])
                check(511)
                check(512)
                self.assertEqual(post.call_count, 1)
                check(600)
                self.assertEqual(post.call_count, 2)
                self.assertIn('swapping', post.call_args_list[1].args[2].lower())
                check(600)
                self.assertEqual(post.call_count, 2)
                for _ in range(watchdog.ALERT_COOLDOWN_SECONDS // 60 - 1):
                    check(600)
                self.assertEqual(post.call_count, 4)

    def test_failed_check_breaks_consecutive_measurements(self):
        samples = iter(['2G', 'unknown', '2G'])
        def sleep(_):
            self.size = next(samples)
        self.size = next(samples)
        self.bzserv_installed = False
        with patch.object(watchdog.time, 'sleep', side_effect=sleep):
            with self.assertRaises(StopIteration):
                watchdog.main()
        self.kill.assert_not_called()


if __name__ == '__main__':
    unittest.main()
