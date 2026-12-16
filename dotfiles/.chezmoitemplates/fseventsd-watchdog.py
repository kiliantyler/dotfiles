"""Recover fseventsd, bzserv, iOS simulator logd and T3 Code's device hub after sustained excessive memory use,
PerfPowerServices after sustained excessive CPU use, and alert on low disk or sustained swapping."""
import datetime
import json
import math
import os
import re
import signal
import subprocess
import time
import urllib.error
import urllib.request

DAEMON = '/System/Library/Frameworks/CoreServices.framework/Versions/A/Frameworks/FSEvents.framework/Versions/A/Support/fseventsd'
BZSERV_DAEMON = '/Applications/Backblaze.app/Contents/MacOS/bzserv'
# PerfPowerServices can spin: one used 57-183% CPU for two days, polling CoreLocation about once a second.
PERFPOWER_DAEMON = '/usr/libexec/PerfPowerServices'
PERFPOWER_CPU_LIMIT = 0.5  # of one core, averaged over each check
PERFPOWER_CHECKS = 5
LIMIT_BYTES = 2 * 1024**3
INTERVAL_SECONDS = 60
COOLDOWN_SECONDS = 600
COMMAND_TIMEOUT_SECONDS = 30
DISK_VOLUME = '/System/Volumes/Data'
DISK_MIN_FREE_BYTES = 100 * 1024**3
# Swap in use only records past pressure: macOS leaves idle pages there. Alert on what is written to it now.
SWAPOUT_MAX_BYTES_PER_MINUTE = 512 * 1024**2
ALERT_COOLDOWN_SECONDS = 6 * 3600
ALERTS_ENV_PATH = '/etc/mac-alerts.env'
# A simulator's logd can outlive its device and leak; one reached 78 GB in seven hours.
SIMULATOR_LOGD = re.compile(r'\.simruntime/Contents/Resources/RuntimeRoot/usr/libexec/logd$')
# T3 Code's Device panel server, run by T3 Code as Node; one held 5.1 GB, nearly all swapped, after four idle days.
DEVICE_HUB = re.compile(r'/\.t3/tools/expo-device-hub/[^/]+/node_modules/expo-device-hub/dist/server/cli\.mjs( |$)')
SWAP_USED_RE = re.compile(r'\bused\s*=\s*([0-9]+(?:\.[0-9]+)?)\s*([KMGT]?)B?')


def output(*args):
    return subprocess.run(args, check=True, capture_output=True, text=True,
                          timeout=COMMAND_TIMEOUT_SECONDS,
                          env={'PATH': '/usr/bin:/bin:/usr/sbin:/sbin',
                               'LC_ALL': 'C'}).stdout


def current_pid(service='system/com.apple.fseventsd'):
    match = re.search(r'^\s*pid = ([0-9]+)\s*$',
                      output('/bin/launchctl', 'print', service),
                      re.MULTILINE)
    if not match or int(match[1]) <= 1:
        raise ValueError(f'launchd did not report a valid PID for {service}')
    return int(match[1])


def footprint(pid):
    # RSS misses swapped-out allocations, which dominated the original leak.
    summary = output('/usr/bin/vmmap', '-summary', str(pid))
    match = re.search(r'^Physical footprint:\s*([0-9]+(?:\.[0-9]+)?)\s*([KMGT]?)B?\s*$',
                      summary, re.MULTILINE)
    if not match:
        raise ValueError('vmmap did not report a physical footprint')
    size = float(match[1]) * 1024**(' KMGT'.index(match[2]) if match[2] else 0)
    if not math.isfinite(size):
        raise ValueError('vmmap reported an invalid physical footprint')
    return size


def cpu_seconds(pid):
    """Cumulative CPU time, from ps's [dd-][hh:]mm:ss.cc."""
    text = output('/bin/ps', '-p', str(pid), '-o', 'time=').strip()
    match = re.fullmatch(r'(?:([0-9]+)-)?((?:[0-9]+:){1,2}[0-9]+(?:\.[0-9]+)?)', text)
    if not match:
        raise ValueError('ps did not report CPU time')
    seconds = 0.0
    for part in match[2].split(':'):
        seconds = seconds * 60 + float(part)
    return seconds + int(match[1] or 0) * 86400


def swap_used_bytes():
    summary = output('/usr/sbin/sysctl', '-n', 'vm.swapusage')
    match = SWAP_USED_RE.search(summary)
    if not match:
        raise ValueError('sysctl did not report swap usage')
    size = float(match[1]) * 1024**(' KMGT'.index(match[2]) if match[2] else 0)
    if not math.isfinite(size):
        raise ValueError('sysctl reported invalid swap usage')
    return size


def swapout_bytes():
    """Bytes written to swap since boot, from vm_stat."""
    text = output('/usr/bin/vm_stat')
    page = re.search(r'page size of ([0-9]+) bytes', text)
    count = re.search(r'^Swapouts:\s+([0-9]+)\.$', text, re.MULTILINE)
    if not page or not count:
        raise ValueError('vm_stat did not report swapouts')
    return int(count[1]) * int(page[1])


def disk_free_bytes(path=DISK_VOLUME):
    stat = os.statvfs(path)
    return stat.f_bavail * stat.f_frsize


def load_alert_config(path=ALERTS_ENV_PATH):
    if not os.path.isfile(path):
        return None
    values = {}
    with open(path, encoding='utf-8') as handle:
        for raw in handle:
            line = raw.strip()
            if not line or line.startswith('#') or '=' not in line:
                continue
            key, val = line.split('=', 1)
            values[key.strip()] = val.strip().strip('"').strip("'")
    url = values.get('COWTAIL_URL', '').rstrip('/')
    token = values.get('COWTAIL_TOKEN', '')
    return (url, token) if url and token else None


def post_cowtail_alert(url, token, title, body, dedupe_key):
    payload = json.dumps({
        'kind': 'alert',
        'urgency': 'now',
        'title': title,
        'body': body,
        'dedupeKey': dedupe_key,
    }).encode('utf-8')
    req = urllib.request.Request(
        f'{url}/actions/api/items',
        data=payload,
        method='POST',
        headers={
            'Authorization': f'Bearer {token}',
            'Content-Type': 'application/json',
            'User-Agent': 'mac-watchdog',
        },
    )
    with urllib.request.urlopen(req, timeout=10) as response:
        response.read()


def matching(pattern, field):
    """Map each running process whose ps `field` (comm: executable, command: with arguments) matches pattern to its
    (uid, field) identity."""
    found = {}
    for line in output('/bin/ps', '-Ao', f'pid=,uid=,{field}=').splitlines():
        fields = line.split(maxsplit=2)
        if len(fields) == 3 and pattern.search(fields[2]):
            found[int(fields[0])] = (fields[1], fields[2])
    return found


def log(message):
    print(datetime.datetime.now().astimezone().isoformat(timespec='seconds'),
          message, flush=True)


class ServiceGuard:
    def __init__(self, name, service, daemon, limit_bytes=LIMIT_BYTES,
                 cooldown_seconds=COOLDOWN_SECONDS, optional=False, cpu_limit=None, checks=2):
        self.name = name
        self.cpu_limit = cpu_limit  # share of one core between checks; None skips the CPU check
        self.checks = checks
        self.cpu_sample = None  # (pid, CPU seconds, monotonic time) at the last check
        self.service = service
        self.daemon = daemon
        self.limit_bytes = limit_bytes
        self.cooldown_seconds = cooldown_seconds
        self.optional = optional
        self.pid = None
        self.over_limit = 0
        self.signalled_pid = None
        self.last_signal = -math.inf

    def reset(self):
        self.over_limit = 0

    def poll(self):
        try:
            pid = current_pid(self.service)
        except (ValueError, subprocess.SubprocessError):
            if self.optional:
                self.pid, self.over_limit = None, 0
                return
            raise
        size = footprint(pid)
        if pid != self.pid:
            if self.signalled_pid is not None and self.signalled_pid == self.pid:
                log(f'launchd replaced {self.name} PID {self.pid} with PID {pid}')
            self.pid, self.over_limit = pid, 0
        cpu = self.cpu_share(pid)
        if size >= self.limit_bytes:
            reason = f'footprint {size / 1024**3:.2f} GiB exceeded {self.limit_bytes / 1024**3:.0f} GiB'
        elif self.cpu_limit is not None and cpu >= self.cpu_limit:
            reason = f'CPU {cpu:.0%} of one core exceeded {self.cpu_limit:.0%}'
        else:
            reason = None
        self.over_limit = self.over_limit + 1 if reason else 0
        if (self.over_limit < self.checks or pid == self.signalled_pid or
                time.monotonic() - self.last_signal < self.cooldown_seconds):
            return
        # Recheck launchd ownership and executable identity immediately before signalling.
        identity = output('/bin/ps', '-p', str(pid), '-o', 'uid=', '-o', 'comm=').strip().split(maxsplit=1)
        if current_pid(self.service) != pid or identity != ['0', self.daemon]:
            self.over_limit = 0
            raise ValueError(f'{self.name} identity changed before recovery')
        os.kill(pid, signal.SIGTERM)
        self.signalled_pid, self.last_signal = pid, time.monotonic()
        log(f'sent SIGTERM to {self.name} PID {pid}: {reason} on {self.checks} consecutive checks')

    def cpu_share(self, pid):
        """CPU time used since the previous check, as a share of one core; 0 without a baseline for this PID."""
        if self.cpu_limit is None:
            return 0.0
        sample, previous = (pid, cpu_seconds(pid), time.monotonic()), self.cpu_sample
        self.cpu_sample = sample
        if not previous or previous[0] != pid or sample[2] <= previous[2]:
            return 0.0
        return (sample[1] - previous[1]) / (sample[2] - previous[2])


class ProcessGuard:
    """Memory recovery for processes found by what they run, not by a launchd service: any number, any user."""

    def __init__(self, name, pattern, field='comm'):
        self.name, self.pattern, self.field = name, pattern, field
        self.over_limit = {}

    def reset(self):
        self.over_limit = {}

    def poll(self):
        counts = {}
        for pid, identity in matching(self.pattern, self.field).items():
            try:
                size = footprint(pid)
            except (ValueError, subprocess.SubprocessError):
                continue  # exited between ps and vmmap; its count starts over
            counts[pid] = self.over_limit.get(pid, 0) + 1 if size >= LIMIT_BYTES else 0
            if counts[pid] < 2:
                continue
            del counts[pid]
            # Recheck identity immediately before signalling: the PID may have been reused.
            if matching(self.pattern, self.field).get(pid) != identity:
                log(f'{self.name} PID {pid} changed identity; no recovery requested')
                continue
            os.kill(pid, signal.SIGTERM)
            log(f'sent SIGTERM to {self.name} PID {pid}: footprint {size / 1024**3:.2f} GiB '
                'exceeded 2 GiB on two consecutive checks')
        self.over_limit = counts


class Watchdog:
    def __init__(self, alerts_env_path=ALERTS_ENV_PATH):
        self.fseventsd = ServiceGuard('fseventsd', 'system/com.apple.fseventsd', DAEMON)
        self.bzserv = ServiceGuard('bzserv', 'system/com.backblaze.bzserv', BZSERV_DAEMON, optional=True)
        self.perfpowerservices = ServiceGuard('PerfPowerServices', 'system/com.apple.PerfPowerServices',
                                              PERFPOWER_DAEMON, optional=True, cpu_limit=PERFPOWER_CPU_LIMIT,
                                              checks=PERFPOWER_CHECKS)
        self.simulator_logd = ProcessGuard('simulator logd', SIMULATOR_LOGD)
        # T3 Code starts a new hub when the Device panel or a device tool next needs one.
        self.device_hub = ProcessGuard('T3 device hub', DEVICE_HUB, field='command')
        self.alerts_env_path = alerts_env_path
        self.alert_streaks = {'low-disk': 0, 'swapping': 0}
        self.last_alert = {'low-disk': -math.inf, 'swapping': -math.inf}
        self.swapout_sample = None  # (bytes written to swap since boot, monotonic time) at the last check

    @property
    def over_limit(self):
        return self.fseventsd.over_limit

    @over_limit.setter
    def over_limit(self, value):
        self.fseventsd.over_limit = value

    def poll(self):
        self.fseventsd.poll()

    def poll_bzserv(self):
        self.bzserv.poll()

    def poll_simulators(self):
        self.simulator_logd.poll()

    def _maybe_alert(self, kind, triggered, title, body):
        if not triggered:
            self.alert_streaks[kind] = 0
            return
        self.alert_streaks[kind] += 1
        now = time.monotonic()
        if self.alert_streaks[kind] < 2 or now - self.last_alert[kind] < ALERT_COOLDOWN_SECONDS:
            return
        config = load_alert_config(self.alerts_env_path)
        if not config:
            return
        url, token = config
        day = datetime.datetime.now().astimezone().date().isoformat()
        try:
            post_cowtail_alert(url, token, title, body, f'mac-watchdog:{kind}:{day}')
            self.last_alert[kind] = now
            log(f'sent Cowtail alert ({kind}): {title}')
        except (OSError, urllib.error.URLError) as error:
            log(f'Cowtail alert failed ({kind}): {error}')

    def poll_resources(self):
        free_bytes = disk_free_bytes()
        self._maybe_alert(
            'low-disk',
            free_bytes < DISK_MIN_FREE_BYTES,
            f'Mac low disk: {free_bytes / 1024**3:.1f} GiB free',
            f'{DISK_VOLUME} has {free_bytes / 1024**3:.1f} GiB available (threshold: {DISK_MIN_FREE_BYTES / 1024**3:.0f} GiB).',
        )
        sample, previous = (swapout_bytes(), time.monotonic()), self.swapout_sample
        self.swapout_sample = sample
        rate = ((sample[0] - previous[0]) / (sample[1] - previous[1]) * 60
                if previous and sample[1] > previous[1] else 0)
        swap_bytes = swap_used_bytes()
        self._maybe_alert(
            'swapping',
            rate >= SWAPOUT_MAX_BYTES_PER_MINUTE,
            f'Mac swapping: {rate / 1024**3:.1f} GiB a minute written to swap',
            f'macOS wrote {rate / 1024**3:.1f} GiB a minute to swap on consecutive checks '
            f'(threshold: {SWAPOUT_MAX_BYTES_PER_MINUTE / 1024**2:.0f} MiB a minute); '
            f'{swap_bytes / 1024**3:.1f} GiB of swap is in use.',
        )


def main():
    watchdog = Watchdog()
    log('watching fseventsd, bzserv, PerfPowerServices, simulator logd, T3 device hub, disk, and swapping every 60 '
        'seconds; 2 GiB memory limit, two checks (PerfPowerServices also 50% CPU, five checks), 600-second cooldown')
    while True:
        for guard in (watchdog.fseventsd, watchdog.bzserv, watchdog.perfpowerservices, watchdog.simulator_logd,
                      watchdog.device_hub):
            try:
                guard.poll()
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                guard.reset()
                log(f'{guard.name} check failed; no recovery requested: {error}')
        try:
            watchdog.poll_resources()
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            log(f'resource check failed: {error}')
        time.sleep(INTERVAL_SECONDS)


if __name__ == '__main__':
    main()
