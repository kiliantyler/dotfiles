import json
import runpy
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

SCRIPT = Path(__file__).resolve().parents[1] / "dotfiles/.chezmoiscripts/run_after_sync-simlock.py"


class SimlockSettingsTest(unittest.TestCase):
    def test_only_the_gateway_mac_receives_local_capacity_overrides(self):
        sync = runpy.run_path(str(SCRIPT))["sync"]
        with tempfile.TemporaryDirectory() as tmp, patch("subprocess.run") as run:
            home = Path(tmp)
            worker = home / ".simlock/config.json"
            worker.parent.mkdir()
            worker.write_text(json.dumps({"gateway": {"token": "fixture", "label": "worker"}}))
            sync(home)
            run.assert_not_called()

            gateway = home / ".simlock/gateway/config.json"
            gateway.parent.mkdir()
            gateway.write_text("{}")
            sync(home)
            for call in run.call_args_list:
                argv = call.args[0]
                self.assertEqual(call.kwargs["env"]["SIMLOCK_HOME"], str(worker.parent))
                self.assertNotIn("fixture", argv)
                self.assertFalse(argv[-2].startswith("gateway."))
                if argv[0] == "simlock":
                    self.assertIn(argv[1], ["--local", "--gateway"])
                    self.assertEqual(argv[2:4], ["config", "set"])
                    self.assertNotEqual(argv[-2], "capabilities.agent-device.command")
                    self.assertTrue(argv[1] == "--local" or not argv[-2].startswith("capacity."))
            settings = {call.args[0][-2]: call.args[0][-1] for call in run.call_args_list}
            self.assertEqual(settings["warmPool.enabled"], "true")
            self.assertEqual(settings["warmPool.learn"], "false")
            self.assertEqual(settings["warmPool.maxConcurrentBoots"], "2")
            targets = json.loads(settings["warmPool.targets"])
            self.assertEqual({t["model"] for t in targets}, {"iPad Pro 11-inch (M5)", "iPhone 18 Pro", "iPhone Duo"})
            self.assertTrue(all(t["mode"] == "full" and t["platform"] == "ios" for t in targets))
            self.assertEqual(settings["memoryPressure.pauseNewDevices.level"], "warn")
            self.assertLessEqual(int(settings["capacity.config.ramBudget.iosBytesPerDevice"]) * int(settings["sim"]),
                                 32 * 1024**3)
            self.assertLessEqual(sum(t["count"] for t in targets) + int(settings["warmPool.reserveRunning.ios"]),
                                 int(settings["sim"]))
            self.assertEqual(settings["capacity.config.limits.ios.maxRunning"], settings["sim"])
            self.assertEqual(int(settings["total"]), int(settings["sim"]) + int(settings["build"]))
