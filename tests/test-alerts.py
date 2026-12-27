"""Controller alert state and offline end-to-end delivery checks."""

import contextlib
import fcntl
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts/alerts"))
import main as alerts
from rules import GIB, MIB, evaluate


def snapshot():
    db = {"connections": 1, "waiting": 0, "bytes": GIB}
    return {"nodes": {
        "node-a": {"up": True, "disk_free_bytes": 40 * GIB, "primary": True,
                   "core": True, "sync_ready": True, "lag_bytes": 0,
                   "traffic": {"epoch": "1:1", "in_bytes": 0, "out_bytes": 0},
                   "databases": {"demo": db, "unmonitored": db}},
        "node-b": {"up": True, "disk_free_bytes": 40 * GIB, "primary": False,
                   "core": False, "lag_bytes": 0, "databases": {}},
    }}


class Rules(unittest.TestCase):
    def setUp(self):
        self.cfg = json.loads(alerts.EXAMPLE.read_text())
        self.cfg["databases"]["demo"] = {"storage_gib": 10, "connections": 10}
        self.data = snapshot()
        self.leader, self.replica = self.data["nodes"].values()
        self.db = self.leader["databases"]["demo"]
        self.state, self.time = {}, 0

    def step(self, elapsed=60):
        self.time += elapsed
        events = evaluate(self.cfg, self.data, self.state, self.time)
        return {e["key"]: e["level"] for e in events}

    def test_storage_escalation_dedup_and_recovery(self):
        for value, level in [(8, 1), (9, 2), (10, 3), (8, 1), (7, 0)]:
            self.db["bytes"] = value * GIB
            if level != 3:
                self.assertEqual(self.step(), {})
            self.assertEqual(self.step(), {"storage/demo": level})
            self.assertEqual(self.step(), {})

    def test_observations_do_not_bridge_a_gap(self):
        self.db.update(connections=10, waiting=2)
        self.replica["lag_bytes"] = 64 * MIB
        self.leader["sync_ready"] = False
        self.assertEqual(self.step(), {})
        self.assertEqual(self.step(301), {})
        self.assertEqual(self.step(), {"locks/demo": 1, "connections/demo": 2, "lag/node-b": 1, "sync": 2})
        self.leader["databases"].clear()
        self.replica["lag_bytes"] = None
        self.step()
        self.assertEqual(self.step(), {"missing/demo": 2})
        self.assertIn("lag/node-b", self.state["active"])
        self.assertIn("connections/demo", self.state["active"])

    def test_primary_loss_switch_and_two_primaries(self):
        self.step()
        self.leader["up"] = False
        self.step()
        self.assertEqual(self.step(), {"node/node-a": 2, "primary": 2})
        self.replica.update(primary=True, databases=self.leader["databases"])
        self.assertEqual(self.step(), {"leader": 1})
        self.assertEqual(self.step(), {"primary": 0})
        self.leader["up"] = True
        self.assertEqual(self.step(), {"primary": 2})
        self.leader["up"] = False
        self.step()
        self.assertNotIn("primary", self.step())
        self.assertIn("primary", self.state["active"])
        self.leader.update(up=True, primary=False)
        self.step()
        self.assertEqual(self.step()["primary"], 0)

    def test_no_recovery_on_incomplete_collection(self):
        self.leader["disk_free_bytes"] = GIB
        self.db["bytes"] = 10 * GIB
        self.assertEqual(self.step(), {"disk/node-a": 2, "storage/demo": 3})
        self.data = {}
        self.step()
        self.assertEqual(self.step(), {"collection": 2})
        self.assertEqual(set(self.state["active"]), {"storage/demo", "disk/node-a", "collection"})

    def test_frontend_rate_restart_and_dropped_measurement(self):
        self.cfg["confirm_samples"] = 1
        self.assertEqual(self.step(), {})
        traffic = self.leader["traffic"]
        traffic["out_bytes"] = 50 * MIB * 60
        self.assertEqual(self.step(), {"traffic/node-a": 1})
        self.assertEqual(self.state["traffic"]["node-a"]["tx_mib_s"], 50)
        traffic.update(out_bytes=10)
        self.assertEqual(self.step(), {})
        traffic.update(epoch="1:2", out_bytes=0)
        self.assertEqual(self.step(), {})
        self.leader["traffic"] = None
        self.assertEqual(self.step(), {"traffic_probe/node-a": 1})
        self.leader["traffic"] = traffic
        self.assertEqual(self.step(), {"traffic_probe/node-a": 0})
        self.assertEqual(self.step(), {"traffic/node-a": 0})

    def test_invalid_budgets_fail_closed(self):
        for name, value in (("label", "bad\n"), ("confirm_samples", True),
                            ("disk_free_gib", float("nan")), ("webhook", "bad"),
                            ("databases", {"x": {"storage_gib": 0, "connections": 1}})):
            with self.assertRaises(ValueError):
                alerts.validate({**self.cfg, name: value})


class Controller(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.config = self.root / "config.json"
        self.state = self.root / "state.json"
        self.log = self.root / "events.jsonl"
        self.data = snapshot()
        self.data["nodes"]["node-a"]["disk_free_bytes"] = GIB
        self.stream = io.StringIO()
        for cm in (contextlib.redirect_stdout(self.stream), contextlib.redirect_stderr(self.stream)):
            cm.__enter__()
            self.addCleanup(cm.__exit__, None, None, None)
        sample = patch.object(alerts, "collect", return_value=self.data)
        self.collect = sample.start()
        self.addCleanup(sample.stop)
        sender = patch.object(alerts.feishu, "_post", return_value=None)
        self.post = sender.start()
        self.addCleanup(sender.stop)
        self.invoke("init")

    def invoke(self, action):
        return alerts.main(action, self.root)

    def enable(self):
        self.token, self.secret = str(uuid.uuid4()), str(uuid.uuid4())
        url = "https://open.feishu.cn" + "/open-apis/bot/v2/hook/" + self.token
        with patch.object(sys.stdin, "isatty", return_value=True), \
                patch.object(alerts.getpass, "getpass", side_effect=[url, self.secret]):
            self.assertEqual(self.invoke("configure"), 0)
        self.invoke("check")
        self.post.assert_not_called()

    def test_init_and_preview_no_mutations(self):
        self.enable()
        original = self.config.read_bytes()
        self.invoke("init")
        self.assertEqual(self.config.read_bytes(), original)
        self.invoke("preview")
        self.post.assert_not_called()
        self.assertFalse(self.log.exists() or self.state.exists())
        self.assertNotIn("unmonitored", self.stream.getvalue())
        for path in self.root.iterdir():
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_off_by_default_rotate_local_log(self):
        with patch.object(alerts, "LOG_SIZE", 1):
            for _ in range(6):
                self.invoke("run")
        self.invoke("status")
        self.invoke("log")
        self.post.assert_not_called()
        self.assertEqual(len(list(self.root.glob("events.jsonl*"))), 3)
        self.assertNotIn("unmonitored", self.stream.getvalue())
        self.assertIn("disk/node-a", self.stream.getvalue())

    def test_signed_once_across_processes_and_recovery(self):
        self.enable()
        self.invoke("run")
        self.invoke("run")
        self.post.assert_called_once()
        payload = json.loads(self.post.call_args.args[1])
        self.assertTrue(payload["sign"])
        self.assertIn("严重", payload["content"]["text"])
        self.data["nodes"]["node-a"]["disk_free_bytes"] = 50 * GIB
        self.invoke("run")
        self.invoke("run")
        self.assertEqual(self.post.call_count, 2)
        self.assertIn("恢复", json.loads(self.post.call_args.args[1])["content"]["text"])
        self.assertEqual(alerts.read(self.state)["active"], {})

    def test_delivery_failure_redacted_bounded_retry_and_no_duplicate_restart(self):
        self.enable()
        self.post.side_effect = OSError(self.token + self.secret)
        for _ in range(3):
            self.assertEqual(self.invoke("run"), 1)
        self.assertEqual(self.invoke("run"), 0)
        self.assertEqual(self.post.call_count, 3)
        self.invoke("log")
        self.invoke("status")
        output = self.stream.getvalue() + self.state.read_text() + self.log.read_text()
        self.assertIn("retry_exhausted", output)
        self.assertNotIn(self.token, output)
        self.assertNotIn(self.secret, output)

    def test_collection_failure_does_not_clear_incident(self):
        self.invoke("run")
        self.collect.side_effect = RuntimeError("private error")
        self.assertEqual(self.invoke("run"), 1)
        self.assertEqual(self.invoke("run"), 1)
        self.assertEqual(set(alerts.read(self.state)["active"]), {"collection", "disk/node-a"})
        self.assertNotIn("private error", self.stream.getvalue() + self.log.read_text())

    def test_invalid_hook_does_not_block_local_alerts(self):
        self.enable()
        (self.root / "feishu.json").chmod(0o644)
        self.assertEqual(self.invoke("run"), 1)
        self.assertIn("feishu_config", self.log.read_text())
        self.assertIn("disk/node-a", self.log.read_text())
        self.post.assert_not_called()

    def test_enable_while_active_and_retire_budget(self):
        cfg = alerts.read(self.config)
        cfg["databases"]["demo"] = {"connections": 5, "storage_gib": 1}
        alerts.save(self.config, cfg)
        self.invoke("run")
        self.enable()
        self.invoke("run")
        self.post.assert_called_once()
        body = json.loads(self.post.call_args.args[1])["content"]["text"]
        self.assertIn("仍在告警", body)
        self.assertIn("demo", body)
        alerts.save(self.config, {**cfg, "databases": {}, "feishu": True})
        self.invoke("run")
        self.post.assert_called_once()
        self.assertNotIn("storage/demo", alerts.read(self.state)["active"])
        self.assertIn("budget_removed", self.log.read_text())

    def test_test_sends_only_when_enabled(self):
        with self.assertRaises(ValueError):
            self.invoke("test")
        self.enable()
        self.invoke("test")
        self.post.assert_called_once()
        self.collect.assert_not_called()

    def test_unsafe_paths_and_lock(self):
        fd = os.open(self.root, os.O_DIRECTORY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            with self.assertRaises(BlockingIOError):
                self.invoke("run")
        finally:
            os.close(fd)
        self.state.symlink_to(self.config)
        with self.assertRaises(ValueError):
            self.invoke("run")
        self.collect.assert_not_called()


if __name__ == "__main__":
    unittest.main()
