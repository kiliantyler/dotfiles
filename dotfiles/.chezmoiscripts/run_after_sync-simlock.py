#!/usr/bin/env python3
"""Apply portable Simlock settings without copying the enrolled worker’s credentials."""
import json
import os
from pathlib import Path
import subprocess

SIMULATORS = 3
BUILDS = 4
COMMON = {
    "capabilities.stream.enabled": True,
    "capabilities.input.enabled": True,
    "capabilities.agent-device.enabled": True,
    "lease.maxPerRequester": 2,
    "update.check": False,
}


def sync(home):
    worker = home / ".simlock/config.json"
    gateway = home / ".simlock/gateway/config.json"
    if not gateway.is_file() or not worker.is_file():
        return
    # A shell may point at a different Simlock installation.
    env = dict(os.environ, HOME=str(home), SIMLOCK_HOME=str(worker.parent))

    def sync_settings(path, command, settings):
        # The daemon reports the old capacity until restart. Compare against
        # persisted settings and let each tool write only its own changed keys.
        saved = json.loads(path.read_text()) if path.exists() else {}
        for key, value in settings.items():
            current = saved
            for part in key.split("."):
                current = current.get(part) if isinstance(current, dict) else None
            if current != value or type(current) is not type(value):
                argument = value if isinstance(value, str) else json.dumps(value)
                subprocess.run([*command, key, argument], env=env, check=True, stdout=subprocess.DEVNULL)

    sync_settings(gateway, ["simlock", "--gateway", "config", "set"], COMMON)
    sync_settings(worker, ["simlock", "--local", "config", "set"], {
        **COMMON,
        "capabilities.fseventsd.enabled": False,
        "android.virtualDevices": False,
        "downloads.policy": "never",
        "ios.simulator.audio": False,
        "warmPool.enabled": True,
        "warmPool.learn": False,
        # All three slots can warm when idle. Simlock evicts idle devices for other demand.
        "warmPool.reserveRunning.ios": 0,
        "warmPool.maxConcurrentBoots": 2,
        # Custom slim service lists require a reboot. Full targets can serve XCTest as-is.
        "warmPool.targets": [
            {"platform": "ios", "model": model, "mode": "full", "count": 1}
            for model in ("iPad Pro 11-inch (M5)", "iPhone 18 Pro", "iPhone Duo")
        ],
        "capacity.config.limits.maxRunning": SIMULATORS,
        "capacity.config.limits.ios.maxRunning": SIMULATORS,
        "capacity.config.ramBudget.iosBytesPerDevice": 10 * 1024**3,
        "memoryPressure.pauseNewDevices.level": "warn",
    })
    sync_settings(home / ".local/state/test-pool/config.json", [home / ".local/bin/test-pool", "config"], {
        "build": BUILDS,
        "sim": SIMULATORS,
        "total": BUILDS + SIMULATORS,
    })


if __name__ == "__main__":
    sync(Path.home())
