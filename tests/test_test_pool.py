"""test-pool queues agents' xcodebuild, xcrun and swift runs across checkouts, then execs the real tool.

Fake tools stand in for Xcode: each records its start, then blocks until the test opens its gate, so every
assertion waits on an event (a start record, a queue entry, an exit) under one shared ceiling.
"""
from pathlib import Path
import json
import os
import shutil
import signal
import socket
import subprocess
import tempfile
import time
import unittest

SCRIPT = Path(__file__).resolve().parents[1] / 'dotfiles/private_dot_local/bin/executable_test-pool'
AGENT_BIN = SCRIPT.parents[1] / 'agent-bin'
CEILING = 20
PAD, PHONE, SPARE = ('11111111-1111-1111-1111-111111111111', '22222222-2222-2222-2222-222222222222',
                     '33333333-3333-3333-3333-333333333333')
DEVICES = {'devices': {
    'com.apple.CoreSimulator.SimRuntime.iOS-26-0': [{'udid': SPARE, 'name': 'iPad'}],
    'com.apple.CoreSimulator.SimRuntime.iOS-27-1': [{'udid': PAD, 'name': 'iPad'},
                                                     {'udid': PHONE, 'name': 'iPhone'}],
}}
# A fake's wait: a read that times out on a FIFO nobody writes sleeps without forking `sleep` 20 times a second
# (Homebrew bash: macOS's bash 3.2 takes whole seconds only). A fake whose test is gone exits instead of waiting on.
NAP = r'''exec 9<> "$FAKE_DIR/nap"
nap() { [ -d "$FAKE_DIR" ] || exit 1; read -r -t 0.05 -u 9; }
'''
# Every fake Xcode tool. `simctl list` answers at once; anything else records its start and waits for its gate.
FAKE = r'''#!/opt/homebrew/bin/bash
trap 'trap - INT; kill -INT $$' INT  # die of SIGINT like a real tool, not only after the sleeping child does
[ "$1 $2" = "simctl list" ] && exec cat "$FAKE_DIR/devices.json"
if [ "$1" = -version ] && [ -f "$FAKE_DIR/xcode" ]; then exec cat "$FAKE_DIR/xcode"; fi
if [ "$FAKE_TAG" = worker ]; then
    [ ! -f .env ] || exit 80
    if [ -f check-inputs ]; then
        [ -f Example.xcodeproj/project.pbxproj ] && [ "$TEST_RUNNER_UI_TESTING" = 1 ] || exit 83
    fi
    mkdir tests.xcresult
    if [ -f "$FAKE_DIR/startup" ]; then
        session=tests.xcresult/Staging/1_Test/Diagnostics/Action/Runner
        mkdir -p "$session"
        cp "$FAKE_DIR/startup" "$session/Session-test.log"
    fi
    if [ "$1" = test ]; then
        cp Source.swift tests.xcresult/evidence || exit 81
    else
        cp "$3" tests.xcresult/evidence || exit 82
    fi
fi
tag=${FAKE_TAG:-${PWD##*/}}
if [ -n "${FAKE_ECHO:-}" ]; then printf '%s\n' "$0" "$@" "$PWD" "${TEST_POOL_JOB:-}"; cat; exit 7; fi
printf '%s\n' "$@" > "$FAKE_DIR/args-$tag"
echo "start $tag $$ ${TEST_POOL_JOB:-}" >> "$FAKE_DIR/events"
[ -n "${FAKE_NESTED:-}" ] && FAKE_NESTED= FAKE_TAG=$tag-nested xcodebuild build
@NAP@until [ -e "$FAKE_DIR/gates/$tag" ]; do nap; done
exit "${FAKE_STATUS:-0}"
'''.replace('@NAP@', NAP)
# Simlock's CLI. A lease waits while simlock-busy exists, fails once with simlock-fail's "EXIT CODE", or grants a
# device and holds it until the bound PID exits or it is stopped, as Simlock's holder does.
SIMLOCK = r'''#!/opt/homebrew/bin/bash
echo "$*" >> "$FAKE_DIR/simlock-calls"
case "$1 $2" in
  "--local status"|"status --json")
                   if [ "$FAKE_TAG" = worker ]; then exec echo '{"load":{"disk":{"freeBytes":30000000000}},"leases":[],"capacity":{"global":{"reserved":0},"memoryPressure":{"step":"none"}},"queueDepth":0}'; fi
                   [ ! -f "$FAKE_DIR/status.json" ] || exec cat "$FAKE_DIR/status.json"
                   [ ! -f "$FAKE_DIR/idle" ] || exec echo '{"leases":[],"capacity":{"ios":{"running":0}},"queueDepth":0}'
                   exec echo '{"leases":[{}],"capacity":{"ios":{"running":1,"maxRunning":2}},"queueDepth":0}' ;;
  "--local catalog") exec cat "$FAKE_DIR/catalog.json" ;;
esac
while [ $# -gt 0 ]; do case $1 in --device) model=$2 ;; --os) os=$2 ;; --bind-pid) bound=$2 ;; esac; shift; done
log() { echo "$*" >> "$FAKE_DIR/simlock-events"; }
if [ -s "$FAKE_DIR/simlock-fail" ]; then
  read -r status code < "$FAKE_DIR/simlock-fail"; rm "$FAKE_DIR/simlock-fail"
  echo "{\"error\":{\"code\":\"$code\",\"message\":\"refused\"}}" >&2; exit "$status"
fi
trap 'if [ -n "$address" ]; then log ended $address; else log withdrawn $model; fi; exit 0' TERM
@NAP@while [ -e "$FAKE_DIR/simlock-busy" ]; do nap; done
address=$(printf 'AAAAAAAA-0000-0000-0000-%012d' "$bound")  # one device per holder, like Simlock
log granted $address $model $os $bound
echo "{\"device\":{\"address\":\"$address\"},\"environment\":{\"SIMLOCK_IOS_DEVICE_SET\":\"/simlock-set\"},\"lease\":{},\"timing\":{\"estimatedReadyMs\":${FAKE_READY_MS:-60500}}}"
while kill -0 "$bound" 2>/dev/null; do nap; done
log ended $address
'''.replace('@NAP@', NAP)
CATALOG = {'platforms': [{'platform': 'ios', 'modelRuntimes': {'iPhone': ['27.1', '27.3', '27.4'], 'iPad': ['26.0']}}]}


class Pool(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.fake = self.root / 'fake'
        (self.fake / 'gates').mkdir(parents=True)
        (self.fake / 'devices.json').write_text(json.dumps(DEVICES))
        (self.fake / 'events').touch()
        os.mkfifo(self.fake / 'nap')
        real = self.root / 'real'
        real.mkdir()
        for tool in ('xcodebuild', 'xcrun', 'swift'):
            (real / tool).write_text(FAKE)
            (real / tool).chmod(0o755)
        (self.fake / 'pressure').write_text('1')
        (self.fake / 'catalog.json').write_text(json.dumps(CATALOG))
        (real / 'simlock').write_text(SIMLOCK)
        (real / 'simlock').chmod(0o755)
        (real / 'sysctl').write_text(f'#!/bin/sh\nif [ "$FAKE_TAG" = worker ]; then echo 1; else cat {self.fake}/pressure; fi\n')
        (real / 'sysctl').chmod(0o755)
        bin_dir = self.root / 'agent-bin'
        bin_dir.mkdir()
        for tool in ('xcodebuild', 'xcrun', 'swift', 'test-pool'):
            (bin_dir / tool).symlink_to(SCRIPT)
        self.env = {'HOME': str(self.root / 'home'), 'PATH': f'{bin_dir}:{real}:/usr/bin:/bin',
                    'FAKE_DIR': str(self.fake), 'IOS_SIMULATOR_POOL_DIR': str(self.root / 'sim-pool')}
        self.procs = []
        self.addCleanup(self.stop_all)
        # The host's own builds would change every budget; the outside tests turn this back on.
        self.pool('config', 'outside', 'false')

    def stop_all(self):
        # Each started command leads its own process group, so this reaches what it spawned: a nested tool, or one
        # a killed `bash -c` caller left behind, which killing the leader alone would leave waiting forever.
        for p in self.procs:
            try:
                os.killpg(p.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            p.wait()

    def start(self, tag, *command, **env):
        """Run command in its own checkout directory named tag; the fake inside records `start tag`."""
        checkout = self.root / 'checkouts' / tag
        checkout.mkdir(parents=True, exist_ok=True)
        p = subprocess.Popen(command, cwd=checkout, env={**self.env, **env}, start_new_session=True,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.procs.append(p)
        return p

    def pool(self, *args):
        return subprocess.run(['test-pool', *args], env=self.env, capture_output=True, text=True, check=True,
                              timeout=CEILING).stdout

    def started(self):
        return {line.split()[1]: line.split()[2:] for line in (self.fake / 'events').read_text().splitlines()}

    def waiting(self):
        return [j['pid'] for j in json.loads(self.pool('queue', '--json'))]

    def until(self, condition, what):
        deadline = time.monotonic() + CEILING
        while not condition():
            if time.monotonic() > deadline:
                self.fail(f'timed out waiting for {what}; started {sorted(self.started())}, '
                          f'status {self.pool("status")}')
            time.sleep(0.05)

    def until_started(self, *tags):
        self.until(lambda: set(tags) <= set(self.started()), f'{tags} to start')

    def until_waiting(self, *procs):
        self.until(lambda: {p.pid for p in procs} <= set(self.waiting()), 'jobs to queue')

    def finish(self, *procs):
        for p in procs:
            (self.fake / 'gates' / self.tag_of(p)).touch()
        for p in procs:
            p.wait(CEILING)

    def tag_of(self, p):
        return next(tag for tag, rest in self.started().items() if rest[0] == str(p.pid))

    def simlock_daemon(self):
        """A listening socket where Simlock's daemon keeps its own."""
        home = Path(self.env['HOME']) / '.simlock'
        home.mkdir(parents=True)
        daemon = socket.socket(socket.AF_UNIX)
        self.addCleanup(daemon.close)
        daemon.bind(str(home / 'daemon.sock'))
        daemon.listen()

    def sim(self, tag, device, action='test-without-building'):
        return self.start(tag, 'xcodebuild', action, '-xctestrun', 'x.xctestrun',
                          '-destination', f'platform=iOS Simulator,{device}')


class Wrapping(Pool):
    def test_the_real_tool_gets_the_arguments_directory_input_and_exit_status(self):
        cwd = self.root / 'checkouts/echo'
        cwd.mkdir(parents=True)
        out = subprocess.run(['xcodebuild', 'build', '-scheme', 'a b', 'OTHER=1'], cwd=cwd, input='piped\n',
                             env={**self.env, 'FAKE_ECHO': '1'}, capture_output=True, text=True, timeout=CEILING)
        self.assertEqual(out.returncode, 7)
        lines = out.stdout.splitlines()
        self.assertEqual(Path(lines[0]).parent.name, 'real')
        self.assertEqual(lines[1:], ['build', '-scheme', 'a b', 'OTHER=1', str(cwd.resolve()), '1', 'piped'])

    def test_the_tool_keeps_the_wrapper_pid(self):
        build = self.start('build', 'xcodebuild', 'build')
        self.until_started('build')
        self.assertEqual(self.started()['build'][0], str(build.pid))

    def test_probes_and_result_inspection_never_queue(self):
        build = self.start('build', 'xcodebuild', 'build')
        self.until_started('build')
        (self.fake / 'gates/probe').touch()
        for command in (['xcodebuild', '-version'], ['xcodebuild', '-showBuildSettings', 'build'],
                        ['xcodebuild', 'clean'], ['xcrun', 'simctl', 'list', 'devices', 'available', '--json'],
                        ['xcrun', 'xcresulttool', 'get', 'test-results', 'tests'], ['xcrun', '--find', 'swift'],
                        ['swift', '--version'], ['swift', 'package', 'resolve'], ['xcrun', 'xcodebuild', '-list']):
            with self.subTest(command=command):
                subprocess.run(command, env={**self.env, 'FAKE_TAG': 'probe'}, check=True, timeout=CEILING,
                               capture_output=True)
        self.assertIsNone(build.poll())

    def test_a_call_inside_an_admitted_tool_runs_without_queueing_again(self):
        build = self.start('build', 'xcodebuild', 'build', FAKE_NESTED='1')
        self.until_started('build-nested')
        self.assertEqual(self.started()['build-nested'][1], self.started()['build'][1])


class Limits(Pool):
    def test_one_build_at_a_time_in_arrival_order_while_other_classes_proceed(self):
        first = self.start('first', 'xcodebuild', 'build')
        self.until_started('first')
        second = self.start('second', 'swift', 'build')
        self.until_waiting(second)
        third = self.start('third', 'xcodebuild', '-scheme', 'test', 'archive')
        self.until_waiting(second, third)
        package = self.start('package', 'xcrun', 'swift', 'test')
        self.until_started('package')
        self.finish(first)
        self.until_started('second')
        self.assertEqual(self.waiting(), [third.pid])
        self.finish(second)
        self.until_started('third')

    def test_two_simulator_runs_overlap_and_a_third_waits(self):
        self.pool('config', 'total', '5')
        pad, phone = self.sim('pad', f'id={PAD}'), self.sim('phone', f'id={PHONE}')
        self.until_started('pad', 'phone')
        spare = self.sim('spare', f'id={SPARE}')
        self.until_waiting(spare)
        self.finish(phone)
        self.until_started('spare')
        self.assertIsNone(pad.poll())

    def test_the_combined_budget_caps_mixed_classes(self):
        build = self.start('build', 'xcodebuild', 'build')
        sim = self.sim('sim', f'id={PAD}')
        package = self.start('package', 'swift', 'test')
        self.until_started('build', 'sim', 'package')
        second = self.start('second', 'swift', 'test', '--parallel')
        self.until_waiting(second)
        self.finish(build)
        self.until_started('second')

    def test_memory_pressure_lowers_the_budget_without_stopping_running_jobs(self):
        build, sim = self.start('build', 'xcodebuild', 'build'), self.sim('sim', f'id={PAD}')
        self.until_started('build', 'sim')
        (self.fake / 'pressure').write_text('4')
        package = self.start('package', 'swift', 'test')
        self.until_waiting(package)
        self.finish(build)
        self.assertEqual(self.waiting(), [package.pid])
        self.assertIsNone(sim.poll())
        self.finish(sim)
        self.until_started('package')


    def outside(self, action):
        """An xcodebuild outside the queue, as from an ordinary shell or an absolute path. Other builds on this
        Mac may count too, so these tests assert only what one more outside build must change."""
        self.pool('config', 'outside', 'true')
        tool = self.root / 'outside/xcodebuild'
        if not tool.exists():
            tool.parent.mkdir()
            # A Homebrew binary: a copied platform binary such as /bin/bash is killed at launch.
            shutil.copy(os.path.realpath('/opt/homebrew/bin/bash'), tool)
        fifo = self.root / f'outside/{action}.fifo'
        os.mkfifo(fifo)  # blocks in open(); a child process would outlive a kill and hold the test's pipes
        p = subprocess.Popen([tool, '-c', 'read < "$0"', fifo, action], start_new_session=True)
        self.procs.append(p)
        self.until(lambda: p.pid in [x['pid'] for x in json.loads(self.pool('status', '--json'))['external']],
                   'the outside build to show')
        return p

    def test_an_outside_build_counts_toward_the_budget_and_an_outside_test_run_does_not(self):
        build, runner = self.outside('build'), self.outside('test-without-building')
        rows = {x['pid']: x for x in json.loads(self.pool('status', '--json'))['external']}
        self.assertEqual((rows[build.pid]['counted'], rows[runner.pid]['counted']), (True, False))
        self.pool('config', 'total', '2')
        self.start('first', 'xcodebuild', 'build')
        self.until_started('first')
        second = self.start('second', 'swift', 'test')
        self.until_waiting(second)

    def test_outside_builds_never_close_the_queue_even_to_a_job_larger_than_what_they_leave(self):
        self.outside('build')
        self.pool('config', 'total', '2')
        self.start('test', 'xcodebuild', 'test')  # build and sim: two units, one more than outside builds leave
        self.until_started('test')


class Simulators(Pool):
    def test_one_simulator_by_name_or_udid_runs_one_job_and_distinct_ones_overlap(self):
        by_id = self.sim('by-id', f'id={PAD.lower()}')
        self.until_started('by-id')
        by_name = self.sim('by-name', 'name=iPad,OS=latest')
        self.until_waiting(by_name)
        other = self.sim('other', 'name=iPad,OS=26.0')
        self.until_started('other')
        self.finish(by_id)
        self.until_started('by-name')

    def test_a_device_leased_by_another_job_waits_and_its_lease_is_left_alone(self):
        leases = self.root / 'sim-pool/leases'
        leases.mkdir(parents=True)
        holder = subprocess.Popen(['sleep', '600'])
        self.addCleanup(holder.kill)
        lease = leases / f'{PAD}.lock'
        lease.write_text(f'{holder.pid}\n')
        run = self.sim('run', f'id={PAD}')
        self.until_waiting(run)
        holder.kill()
        holder.wait()
        self.until_started('run')
        self.assertEqual(lease.read_text(), f'{holder.pid}\n')

    def test_a_lease_held_by_the_callers_own_job_is_not_a_second_job(self):
        leases = self.root / 'sim-pool/leases'
        leases.mkdir(parents=True)
        lease = leases / f'{PAD}.lock'
        script = (f'echo $$ > {lease}; exec 3>&-; '
                  f'xcodebuild test-without-building -destination "platform=iOS Simulator,id={PAD}"')
        self.start('own', 'bash', '-c', script)
        self.until_started('own')

    def test_a_guarded_launch_after_its_build_skips_the_queue(self):
        # Talaria's test-ios: build for testing on its leased device, then time the runner from xcodebuild's spawn.
        dest = f'platform=iOS Simulator,id={PAD}'
        script = (f'FAKE_TAG=guarded-build xcodebuild build-for-testing -destination "{dest}"; '
                  f'FAKE_TAG=guarded-test xcodebuild test-without-building -destination "{dest}"')
        runner = self.start('runner', 'bash', '-c', script)
        self.until_started('guarded-build')
        other = self.sim('other', f'id={PHONE}')
        self.until_started('other')
        late = self.sim('late', f'id={SPARE}')
        self.until_waiting(late)
        (self.fake / 'gates/guarded-build').touch()
        self.until_started('guarded-test')
        self.assertEqual(self.waiting(), [late.pid])
        (self.fake / 'gates/guarded-test').touch()
        runner.wait(CEILING)
        self.until_started('late')


class Lifecycle(Pool):
    def test_cancelling_a_queued_job_leaves_the_queue_without_running_it(self):
        build = self.start('build', 'xcodebuild', 'build')
        self.until_started('build')
        queued = self.start('queued', 'xcodebuild', 'build')
        self.until_waiting(queued)
        queued.send_signal(signal.SIGTERM)
        self.assertEqual(queued.wait(CEILING), -signal.SIGTERM)
        self.assertEqual(self.waiting(), [])
        self.assertNotIn('queued', self.started())

    def test_interrupting_a_running_tool_reaches_it_and_frees_its_slot(self):
        build = self.start('build', 'xcodebuild', 'build')
        self.until_started('build')
        queued = self.start('queued', 'xcodebuild', 'build')
        self.until_waiting(queued)
        build.send_signal(signal.SIGINT)
        self.assertEqual(build.wait(CEILING), -signal.SIGINT)
        self.until_started('queued')

    def test_a_killed_waiter_does_not_hold_up_the_jobs_behind_it(self):
        build = self.start('build', 'xcodebuild', 'build')
        self.until_started('build')
        killed = self.start('killed', 'xcodebuild', 'build')
        self.until_waiting(killed)
        behind = self.start('behind', 'xcodebuild', 'build')
        self.until_waiting(killed, behind)
        killed.kill()
        killed.wait()
        self.finish(build)
        self.until_started('behind')

    def test_a_tool_outliving_its_caller_keeps_its_slot_until_it_exits(self):
        caller = self.start('orphan', 'bash', '-c', 'xcodebuild build & wait')
        self.until_started('orphan')
        orphan = int(self.started()['orphan'][0])
        queued = self.start('queued', 'xcodebuild', 'build')
        self.until_waiting(queued)
        caller.kill()
        caller.wait()
        self.assertEqual(self.waiting(), [queued.pid])
        (self.fake / 'gates/orphan').touch()
        self.until_started('queued')
        self.until(lambda: subprocess.run(['kill', '-0', str(orphan)], capture_output=True).returncode, 'exit')

    def test_simlock_is_asked_only_when_its_daemon_already_listens(self):
        self.assertIsNone(json.loads(self.pool('status', '--json'))['simlock'])
        self.assertFalse((self.fake / 'simlock-calls').exists())
        self.simlock_daemon()
        self.assertEqual(json.loads(self.pool('status', '--json'))['simlock'],
                         {'leases': 1, 'running': 1, 'maxRunning': 2, 'queueDepth': 0})
        self.assertEqual((self.fake / 'simlock-calls').read_text(), '--local status --json\n')

    def test_status_names_jobs_without_their_arguments(self):
        build = self.start('build', 'xcodebuild', 'build', '-scheme', 'Secret', 'TOKEN=hunter2')
        self.until_started('build')
        status, raw = self.pool('status'), self.pool('status', '--json')
        self.assertIn('xcodebuild build', status)
        for text in (status, raw):
            self.assertNotIn('hunter2', text)
            self.assertNotIn('Secret', text)
        self.assertIn('ok', self.pool('doctor').splitlines()[-1])


if __name__ == '__main__':
    unittest.main()


class SimlockRoute(Pool):
    """Named iOS simulator tests lease from Simlock, the pool T3's Device panel shares; the rest stay as written."""

    def setUp(self):
        super().setUp()
        self.simlock_daemon()

    def named(self, tag, destination='name=iPhone,OS=latest', *extra, **env):
        return self.start(tag, 'xcodebuild', 'test-without-building', '-xctestrun', 'x.xctestrun', '-destination',
                          f'platform=iOS Simulator,{destination}', *extra, '-resultBundlePath', 'r.xcresult', **env)

    def leases(self):
        path = self.fake / 'simlock-events'
        return [line.split() for line in path.read_text().splitlines()] if path.exists() else []

    def granted(self, n):
        self.until(lambda: len([e for e in self.leases() if e[0] == 'granted']) >= n, f'lease {n}')
        return [e for e in self.leases() if e[0] == 'granted'][n - 1]

    def until_ended(self, what):
        self.until(lambda: ['ended', what] in self.leases() or ['withdrawn', what] in self.leases(), f'{what} back')

    def destination(self, tag):
        return (self.fake / f'args-{tag}').read_text().splitlines()

    def job(self, p):
        return next((j for j in json.loads(self.pool('status', '--json'))['jobs'] if j['pid'] == p.pid), None)

    def test_a_named_simulator_test_runs_on_its_own_lease_until_the_tool_exits(self):
        run = self.named('run', FAKE_STATUS='65')
        self.until_started('run')
        _, address, model, runtime, bound = self.granted(1)
        self.assertEqual((model, runtime, bound), ('iPhone', '27.3', str(run.pid)))
        self.assertEqual(self.destination('run'), [
            'test-without-building', '-xctestrun', 'x.xctestrun', '-destination', f'platform=iOS Simulator,id={address}',
            '-resultBundlePath', 'r.xcresult', '-DVTSimulatorSetLocation=/simlock-set'])
        self.assertNotIn(['ended', address], self.leases())
        self.finish(run)
        self.assertEqual(run.returncode, 65)
        self.until_ended(address)

    def test_local_runner_timing_tracks_the_first_install_and_readiness_across_midnight(self):
        run = self.named('timed', FAKE_READY_MS='0')
        self.until_started('timed')
        self.session_log('timed').write_text(
            "23:59:58.000 xcodebuild[1:2] id: Installing app at path: /private/Runner.app and options: {\n"
            "00:00:03.500 xcodebuild[1:2] id: Installed app at path: /private/Runner.app and options: {\n"
            "00:00:05.000 Runner[2:3] Notifying test runner ready\n"
            "00:00:06.000 xcodebuild[1:2] id: Installing app at path: /private/App.app and options: {\n")
        self.until(lambda: any('startupMs' in row for row in json.loads(self.pool('timings'))), 'startup sample')
        self.finish(run)
        rows = json.loads(self.pool('timings'))
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]['installMs'], rows[0]['startupMs']), (5500, 7000))
        row = rows[0]
        self.assertEqual(row.get('startup_seconds'), 7)
        self.assertEqual(row['wait_seconds'], row['waitMs'] / 1000)
        self.assertIs(row['warm_hit'], True)
        self.assertEqual(row['host'], 'local')
        self.assertIn('warm hits: 1/1', self.pool('status'))
        self.assertNotIn('/private', str(rows))

    def test_killing_the_command_group_still_returns_the_lease(self):
        run = self.named('cancelled')
        self.until_started('cancelled')
        _, address, *_ = self.granted(1)
        os.killpg(run.pid, signal.SIGKILL)
        self.assertEqual(run.wait(CEILING), -signal.SIGKILL)
        self.until_ended(address)

    def session_log(self, tag):
        path = self.root / f'checkouts/{tag}/r.xcresult/Staging/1_Test/Diagnostics/Action/Runner'
        path.mkdir(parents=True)
        return path / 'Session-test.log'

    def test_leased_tests_overlap_after_staggered_launches(self):
        first = self.named('phone')
        self.until_started('phone')
        second = self.named('pad', 'name=iPad')
        self.granted(2)
        self.until(lambda: (self.job(second) or {}).get('state') in ('starting', 'running'), 'startup gate')
        self.assertNotIn('pad', self.started())
        self.session_log('phone').write_text('00:01:02.003 Runner[2:3] Notifying test runner ready\n')
        self.until_started('pad')
        third = self.named('another')
        self.granted(3)
        self.session_log('pad').write_text('00:01:02.003 Runner[2:3] Notifying test runner ready\n')
        self.until_started('another')
        self.assertTrue(all(p.poll() is None for p in (first, second, third)))
        self.finish(first, second, third)

    def test_repeated_springboard_timeouts_stop_only_the_active_opted_in_case(self):
        self.check_stalls('com.apple.springboard', 'springboardStalls', {})

    def test_only_repeated_timeouts_for_the_same_app_stop_the_case(self):
        self.check_stalls('org.example.browser', 'appStalls', {'source': 'application'},
                          TEST_POOL_WATCH_APP='org.example.browser')

    def check_stalls(self, process, counter, extra, **env):
        run = self.named('watch', TEST_POOL_WATCH_SPRINGBOARD='1', **env)
        self.until_started('watch')
        _, address, *_ = self.granted(1)
        log = self.session_log('watch')
        stall = f"01:02:03.000 Runner[1:2] {process} failed to quiesce within 60s\n"
        other = 'com.apple.springboard' if env else 'org.example.browser'
        log.write_text("Test Case '-[XenonUITests.Suite testFirst]' started.\n" + stall +
                       "Test Case '-[XenonUITests.Suite testFirst]' passed (63 seconds).\n"
                       "Test Case '-[XenonUITests.Suite testSecond]' started.\n" + stall + stall +
                       "01:03:03.000 Runner[1:2] org.example.browser.widget failed to quiesce within 60s\n" +
                       f"01:04:03.000 Runner[1:2] {other} failed to quiesce within 60s\n")
        self.until(lambda: any(row.get(counter) == 2 for row in json.loads(self.pool('timings'))),
                   'two separate cases with one stall each')
        self.assertIsNone(run.poll())
        with log.open('a') as out:
            out.write(stall.replace('01:02:', '01:05:'))
        self.assertEqual(run.wait(CEILING), -signal.SIGINT)
        self.until_ended(address)
        receipt = json.loads((self.root / 'checkouts/watch/r.xcresult.springboard.json').read_text())
        self.assertEqual(receipt, {'test': 'XenonUITests/Suite/testSecond', 'device': address, **extra})
        row = json.loads(self.pool('timings'))[-1]
        self.assertEqual(row[counter], 3)
        self.assertEqual(row['springboardStalls' if env else 'appStalls'], 1 if env else 0)

    def test_a_busy_pool_queues_the_test_and_cancelling_withdraws_the_request(self):
        (self.fake / 'simlock-busy').touch()
        run = self.named('run')
        self.until(lambda: (self.job(run) or {}).get('state') == 'leasing', 'the lease request')
        run.send_signal(signal.SIGTERM)
        self.assertEqual(run.wait(CEILING), -signal.SIGTERM)
        self.until_ended('iPhone')
        self.assertNotIn('run', self.started())
        self.assertIsNone(self.job(run))

    def test_a_leased_test_waits_for_the_host_budget_without_counting_a_simulator_slot(self):
        (self.fake / 'pressure').write_text('4')
        build = self.start('build', 'xcodebuild', 'build')
        self.until_started('build')
        run = self.named('run')
        self.until(lambda: (self.job(run) or {}).get('state') == 'waiting', 'the leased test to queue')
        self.assertEqual(self.job(run)['classes'], {'leased': 1})
        self.finish(build)
        self.until_started('run')

    def test_cancelling_a_granted_test_before_it_starts_returns_the_lease(self):
        (self.fake / 'pressure').write_text('4')
        build = self.start('build', 'xcodebuild', 'build')
        self.until_started('build')
        run = self.named('run')
        _, address, *_ = self.granted(1)
        run.send_signal(signal.SIGTERM)
        self.assertEqual(run.wait(CEILING), -signal.SIGTERM)
        self.until_ended(address)
        self.assertNotIn('run', self.started())

    def test_a_test_outliving_its_caller_keeps_its_lease_until_it_exits(self):
        script = 'xcodebuild test-without-building -destination "platform=iOS Simulator,name=iPhone" & wait'
        caller = self.start('orphan', 'bash', '-c', script)
        self.until_started('orphan')
        _, address, *_ = self.granted(1)
        caller.kill()
        caller.wait()
        orphan = int(self.started()['orphan'][0])
        self.assertEqual([j['state'] for j in json.loads(self.pool('status', '--json'))['jobs'] if j['pid'] == orphan],
                         ['running'])
        self.assertNotIn(['ended', address], self.leases())
        (self.fake / 'gates/orphan').touch()
        self.until_ended(address)

    def test_a_rerun_on_a_retired_lease_device_leases_its_model_again(self):
        first = self.named('first', 'name=iPhone,OS=27.1')
        self.until_started('first')
        self.finish(first)
        _, retired, *_ = self.granted(1)
        rerun = self.named('rerun', f'id={retired.lower()}')
        self.until_started('rerun')
        _, address, model, runtime, _ = self.granted(2)
        self.assertEqual((model, runtime), ('iPhone', '27.1'))
        self.assertIn(f'platform=iOS Simulator,id={address}', self.destination('rerun'))

    def test_recovery_cannot_fall_back_to_an_unleased_destination(self):
        (self.fake / 'gates/unleased').touch()
        run = self.named('unleased', f'id={PAD}', TEST_POOL_REQUIRE_SIMLOCK='1')
        self.assertNotEqual(run.wait(CEILING), 0)
        self.assertNotIn('unleased', self.started())

    def test_destinations_simlock_does_not_serve_run_as_written(self):
        (self.fake / 'gates/kept').touch()
        cases = {'pinned UDID': [f'platform=iOS Simulator,id={PAD}'],
                 'model outside the catalog': ['platform=iOS Simulator,name=iPod'],
                 'runtime outside the catalog': ['platform=iOS Simulator,name=iPhone,OS=26.0'],
                 'not iOS': ['platform=tvOS Simulator,name=iPhone'],
                 'two destinations': ['platform=iOS Simulator,name=iPhone', '-destination',
                                      'platform=iOS Simulator,name=iPad'],
                 'custom device set': ['platform=iOS Simulator,name=iPhone', '-DVTSimulatorSetLocation=/mine']}
        for case, destination in cases.items():
            with self.subTest(case):
                command = ['xcodebuild', 'test-without-building', '-destination', *destination]
                subprocess.run(command, env={**self.env, 'FAKE_TAG': 'kept'}, check=True, timeout=CEILING,
                               capture_output=True)
                self.assertEqual(self.destination('kept'), command[1:])
        self.assertEqual(self.leases(), [])

    def test_without_a_running_simlock_named_tests_keep_their_destination(self):
        (Path(self.env['HOME']) / '.simlock/daemon.sock').unlink()
        (self.fake / 'gates/kept').touch()
        command = ['xcodebuild', 'test-without-building', '-destination', 'platform=iOS Simulator,name=iPhone']
        subprocess.run(command, env={**self.env, 'FAKE_TAG': 'kept'}, check=True, timeout=CEILING)
        self.assertEqual(self.destination('kept'), command[1:])
        self.assertFalse((self.fake / 'simlock-calls').exists())

    def test_a_refused_lease_fails_the_test_instead_of_bypassing_simlock(self):
        (self.fake / 'simlock-fail').write_text('1 UNKNOWN_MODEL')
        out = subprocess.run(['xcodebuild', 'test', '-destination', 'platform=iOS Simulator,name=iPhone'],
                             env=self.env, capture_output=True, text=True, timeout=CEILING)
        self.assertEqual(out.returncode, 1)
        self.assertIn('UNKNOWN_MODEL', out.stderr)
        self.assertEqual(self.started(), {})
        self.assertIn('test-pool config simlock false', out.stderr)
        self.pool('config', 'simlock', 'false')
        (self.fake / 'gates/kept').touch()
        command = ['xcodebuild', 'test', '-destination', 'platform=iOS Simulator,name=iPhone']
        subprocess.run(command, env={**self.env, 'FAKE_TAG': 'kept'}, check=True, timeout=CEILING)
        self.assertEqual(self.destination('kept'), command[1:])

    def test_a_lease_request_that_timed_out_in_simlocks_queue_asks_again(self):
        (self.fake / 'simlock-fail').write_text('10 LEASE_TIMEOUT')
        self.named('run')
        self.until_started('run')

    def test_a_build_for_testing_on_a_named_simulator_keeps_no_simulator_slot(self):
        build = self.start('build', 'xcodebuild', 'build-for-testing', '-destination',
                           'platform=iOS Simulator,name=iPhone,OS=latest')
        self.until_started('build')
        self.assertEqual([j['classes'] for j in json.loads(self.pool('status', '--json'))['jobs']], [{'build': 1}])
        self.assertEqual(self.leases(), [])


class RemoteRoute(Pool):
    """Run the transport and worker over pipes, with fake SSH and Xcode."""

    def setUp(self):
        super().setUp()
        self.simlock_daemon()
        home = Path(self.env['HOME'])
        (home / '.simlock/worker-host').write_text('worker\n')
        (self.fake / 'xcode').write_text('example')
        self.repo = self.root / 'checkouts/run'
        self.repo.mkdir(parents=True)
        subprocess.run(['git', 'init', '-q'], cwd=self.repo, env=self.env, timeout=CEILING, check=True)
        project = self.repo / 'Example.xcodeproj'
        project.mkdir()
        (project / 'project.pbxproj').write_text('example')
        (self.repo / 'Source.swift').write_text('current edits')
        (self.repo / '.env').write_text('not a build input')
        policy = home / '.local/state/test-pool/remote.json'
        policy.write_text(json.dumps({str(self.repo.resolve() / '.git'): {
            'project': project.name, 'inputs': ['Source.swift'], 'keep': ['web', 'store']}}))
        (self.root / 'real/python3').symlink_to(SCRIPT.read_text().split()[0][2:])
        ssh = self.root / 'real/ssh'
        ssh.write_text(r'''#!/bin/bash
echo connected >> "$FAKE_DIR/ssh"
[ -f "$FAKE_DIR/offline" ] && exit 255
unset BASH_ENV TEST_RUNNER_UI_TESTING
export PATH="$FAKE_DIR/../real:/usr/bin:/bin" FAKE_TAG=worker
for command in "$@"; do :; done
eval "${command#*; }"
''')
        ssh.chmod(0o755)
        self.args = ('test', '-scheme', 'Example', '-project', project.name, '-derivedDataPath', 'data',
                     'CODE_SIGNING_ALLOWED=NO', '-destination', 'platform=iOS Simulator,name=iPhone',
                     '-resultBundlePath', 'local.xcresult')

    def test_pressure_routes_current_sources_and_returns_failed_bundle_without_local_retry(self):
        (self.fake / 'idle').touch()
        (self.fake / 'pressure').write_text('2')
        (self.fake / 'gates/run').touch()
        (self.fake / 'gates/worker').touch()
        run = self.start('run', 'xcodebuild', *self.args, FAKE_STATUS='65')
        self.assertEqual(run.wait(CEILING), 65)
        self.assertEqual((self.repo / 'local.xcresult/evidence').read_text(), 'current edits')
        self.assertEqual(set(self.started()), {'worker'})
        self.assertIn('-DVTSimulatorSetLocation=/simlock-set', (self.fake / 'args-worker').read_text())
        self.assertIn('ended ', (self.fake / 'simlock-events').read_text())
        rows = json.loads(self.pool('timings'))
        self.assertEqual([row['host'] for row in rows], ['worker'])
        self.assertIs(rows[0]['warm_hit'], False)
        self.assertIsNone(rows[0]['remote_fallback_reason'])
        self.assertIn('remote XCTest: worker reachable', self.pool('status'))

    def test_idle_host_keeps_its_build_with_bounded_jobs_and_requested_simulator_services(self):
        (self.fake / 'status.json').write_text(json.dumps({
            'warmPool': {'enabled': True, 'targets': [
                {'mode': 'full', 'model': 'iPhone', 'platform': 'ios', 'osVersion': '27.1', 'count': 1},
                {'mode': 'slim', 'model': 'iPhone', 'platform': 'ios', 'osVersion': '27.3', 'count': 1}]}}))
        run = self.start('run', 'xcodebuild', *self.args, '-jobs', '8')
        self.until_started('run')
        args = (self.fake / 'args-run').read_text().splitlines()
        self.assertEqual(args[args.index('-jobs') + 1], '2')
        self.assertIn('--mode slim --except web,store', (self.fake / 'simlock-calls').read_text())
        self.assertFalse((self.fake / 'ssh').exists())
        self.finish(run)

    def test_matching_warm_simulator_serves_the_local_job_without_a_service_reboot(self):
        (self.fake / 'status.json').write_text(json.dumps({
            'leases': [], 'queueDepth': 0, 'capacity': {'ios': {'running': 1, 'warm': 1}},
            'devices': [{'mode': 'full', 'state': 'ready', 'spec': {
                'model': 'iPhone', 'osVersion': '27.3', 'platform': 'ios', 'physical': False}}]}))
        run = self.start('run', 'xcodebuild', *self.args)
        self.until_started('run')
        self.assertFalse((self.fake / 'ssh').exists())
        self.assertIn('--mode full', (self.fake / 'simlock-calls').read_text())
        self.finish(run)

    def test_replenishing_full_target_keeps_the_request_eligible_for_a_warm_grant(self):
        (self.fake / 'status.json').write_text(json.dumps({
            'queueDepth': 1, 'warmPool': {'enabled': True, 'targets': [
                {'mode': 'full', 'model': 'iPhone', 'platform': 'ios', 'osVersion': '27.3',
                 'origin': 'configured', 'count': 1, 'ready': 0, 'booting': 1}]}}))
        run = self.start('run', 'xcodebuild', *self.args, TEST_POOL_HOST='local')
        self.until_started('run')
        self.assertIn('--mode full', (self.fake / 'simlock-calls').read_text())
        self.finish(run)
        # A compatible request can still lose the warm device to another waiter.
        self.assertIs(json.loads(self.pool('timings'))[0]['warm_hit'], False)

    def test_busy_local_worker_sends_prebuilt_products_without_rebuilding(self):
        (self.fake / 'startup').write_text(
            "10:00:00.000 xcodebuild[1:2] Installing app at path: /private/Runner.app\n"
            "10:00:01.000 xcodebuild[1:2] Installed app at path: /private/Runner.app\n"
            "10:00:02.250 Runner[2:3] Notifying test runner ready\n")
        products = self.repo / 'Build/Products'
        products.mkdir(parents=True)
        (products / 'spec.xctestrun').write_text('prebuilt')
        (self.fake / 'gates/worker').touch()
        run = self.start('run', 'xcodebuild', 'test-without-building', '-xctestrun',
                         str(products / 'spec.xctestrun'), *self.args[-4:])
        self.assertEqual(run.wait(CEILING), 0)
        self.assertEqual((self.repo / 'local.xcresult/evidence').read_text(), 'prebuilt')
        self.assertEqual([r['startup_seconds'] for r in json.loads(self.pool('timings'))], [2.25])

    def test_unavailable_worker_keeps_original_local_lease_route(self):
        (self.fake / 'offline').touch()
        run = self.start('run', 'xcodebuild', *self.args)
        self.until_started('run')
        self.assertTrue((self.fake / 'ssh').exists())
        self.assertIn('-DVTSimulatorSetLocation=/simlock-set', (self.fake / 'args-run').read_text())
        self.finish(run)
        rows = json.loads(self.pool('timings'))
        self.assertEqual([row['remote_fallback_reason'] for row in rows], ['unreachable'])
        self.assertEqual(rows[0]['host'], 'local')
        self.assertIsNone(rows[0]['startup_seconds'])
        self.assertIn('remote XCTest: worker unreachable', self.pool('status'))
        self.assertEqual(json.loads(self.pool('status', '--json'))['warm_hits'], {'hits': 0, 'samples': 1})

    def test_other_clones_never_contact_the_worker(self):
        other = self.repo.parent / 'other'
        other.mkdir()
        subprocess.run(['git', 'init', '-q'], cwd=other, env=self.env, timeout=CEILING, check=True)
        shutil.copytree(self.repo / 'Example.xcodeproj', other / 'Example.xcodeproj')
        run = self.start('other', 'xcodebuild', *self.args)
        self.until_started('other')
        self.assertFalse((self.fake / 'ssh').exists())
        self.finish(run)

    def test_disconnect_stops_remote_xcode_and_returns_its_lease(self):
        run = self.start('run', 'xcodebuild', *self.args)
        self.until_started('worker')
        run.kill()
        run.wait(CEILING)
        self.until(lambda: 'ended ' in (self.fake / 'simlock-events').read_text(), 'remote lease release')
        self.assertFalse((self.repo / 'local.xcresult').exists())

    def nested_project(self, **options):
        ios = self.repo / 'app'
        ios.mkdir()
        (self.repo / 'Example.xcodeproj').rename(ios / 'Example.xcodeproj')
        (self.repo / 'Source.swift').rename(ios / 'Source.swift')
        (self.repo / '.gitignore').write_text('*.xcodeproj/\n')
        policy = Path(self.env['HOME']) / '.local/state/test-pool/remote.json'
        policy.write_text(json.dumps({str(self.repo.resolve() / '.git'): {
            'project': 'app/Example.xcodeproj', 'inputs': ['app'], **options}}))
        return ios

    def test_generated_project_runs_from_its_subdirectory_and_returns_implicit_bundle(self):
        (self.nested_project(env=['TEST_RUNNER_UI_TESTING']) / 'check-inputs').touch()
        (self.fake / 'gates/worker').touch()
        run = self.start('run/app', 'xcodebuild', 'test', '-scheme', 'Example', *self.args[-4:-2],
                         TEST_RUNNER_UI_TESTING='1')
        self.assertEqual(run.wait(CEILING), 0)
        results = Path(self.env['HOME']) / '.local/state/test-pool/results'
        self.assertEqual([p.read_text() for p in results.glob('*.xcresult/evidence')], ['current edits'])
        self.assertIn('Example.xcodeproj', (self.fake / 'args-worker').read_text())

    def runner(self, **env):
        self.env.pop('IOS_SIMULATOR_POOL_DIR')
        app = self.nested_project(runner='scripts/test-ios', model='iPhone')
        scripts = app / 'scripts'
        scripts.mkdir()
        (scripts / 'ios-simulator-pool').write_text('ios_pool_simlock() { :; }\n')
        script = scripts / 'test-ios'
        script.write_text(r'''#!/bin/bash
if [ "$FAKE_TAG" != worker ]; then echo local > "$FAKE_DIR/route"; exit; fi
[ "$TALARIA_SIMLOCK" = 1 ] && [ "$4" = TalariaTests/Example ] || exit 77
dir=.codex-tmp/xctest/results
mkdir -p "$dir/run.xcresult"
echo "$4" > "$dir/run.log"
cp Source.swift "$dir/run.xcresult/evidence"
exit 65
''')
        entry = Path(self.env['HOME']) / '.local/bin/test-pool'
        entry.parent.mkdir()
        entry.symlink_to(SCRIPT)
        hook = SCRIPT.parents[2] / 'private_dot_config/agent-path.sh'
        return self.start('run', '/opt/homebrew/bin/bash', str(script), '--repeat', '1', '--',
                          'TalariaTests/Example', BASH_ENV=str(hook), _TALARIA_ENV_LOADED='1', **env)

    def test_project_runner_owns_the_only_lease_and_returns_logs_even_on_failure(self):
        run = self.runner()
        self.assertEqual(run.wait(CEILING), 65)
        results = self.repo / 'app/.codex-tmp/xctest/results'
        self.assertEqual((results / 'run.log').read_text().strip(), 'TalariaTests/Example')
        self.assertEqual((results / 'run.xcresult/evidence').read_text(), 'current edits')
        self.assertFalse((self.fake / 'simlock-events').exists())

    def test_runner_keeps_explicit_devices_on_their_original_host(self):
        run = self.runner(IOS_SIMULATOR_ID=PAD)
        self.assertEqual(run.wait(CEILING), 0)
        self.assertEqual((self.fake / 'route').read_text().strip(), 'local')
        self.assertFalse((self.fake / 'ssh').exists())

    def test_localhost_build_settings_never_travel_to_a_worker(self):
        run = self.start('run', 'xcodebuild', *self.args, 'APP_HOST=localhost:9000')
        self.until_started('run')
        self.assertFalse((self.fake / 'ssh').exists())
        self.finish(run)


class SimulatorPriority(unittest.TestCase):
    def test_prebuilt_tests_keep_utility_priority_and_normal_disk_io(self):
        import runpy
        command = runpy.run_path(str(SCRIPT))['xctest_command']
        self.assertEqual(command('xcodebuild', ['test-without-building']),
                         ['/usr/sbin/taskpolicy', '-c', 'utility', 'xcodebuild', 'test-without-building'])
        self.assertNotIn('throttle', command('xcodebuild', ['test']))
        self.assertIn('throttle', command('xcodebuild', ['-scheme', 'test', 'build-for-testing']))

    def test_only_the_granted_boot_is_lowered_and_automation_is_spared(self):
        import runpy
        from unittest.mock import patch
        lower = runpy.run_path(str(SCRIPT))['lower_simulator_priority']
        table = {20: (1, 0, None, 'launchd_sim'), 21: (20, 0, None, 'photoanalysisd'),
                 10: (1, 0, None, 'launchd_sim'), 11: (10, 0, None, 'SpringBoard'),
                 12: (10, 0, None, 'photoanalysisd'), 13: (12, 0, None, 'helper')}
        with tempfile.TemporaryDirectory() as root:
            grant = {'device': {'address': PAD}, 'environment': {'SIMLOCK_IOS_DEVICE_SET': root}}
            boots = [subprocess.CompletedProcess([], 0, f'launchd_sim {root}/{device}/data/boot.plist')
                     for device in (PHONE, PAD)]
            with (patch.dict(lower.__globals__, processes=lambda _: table, say=lambda _: None),
                  patch.object(subprocess, 'run', side_effect=boots),
                  patch.object(os, 'getpriority', return_value=0),
                  patch.object(os, 'setpriority') as change):
                lower(grant)
            self.assertEqual([call.args[1] for call in change.call_args_list], [12, 13])
