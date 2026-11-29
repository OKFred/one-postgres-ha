#!/usr/bin/env python3
"""Regression checks for disposable receiver cleanup; does not run Docker."""

from contextlib import redirect_stderr, redirect_stdout
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

SPEC = importlib.util.spec_from_file_location("receiver_driver", Path(__file__).with_name("test-receiver.py"))
DRIVER = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(DRIVER)


class ReceiverCleanupTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.work = Path(self.temporary.name)

    def test_owned_container_removal_includes_anonymous_volumes_and_records_exact_ownership(self):
        lab = DRIVER.ReceiverTest.__new__(DRIVER.ReceiverTest)
        lab.identity = "ab" * 8
        lab.work, lab.ownership, lab.events = self.work, {}, []
        lab.containers, lab.network_created = ["owned-container"], False
        lab.baseline = {"networks": ["retained-network"], "images": ["retained-image"], "volumes": ["retained-named-volume"]}
        volume = "d" * 64
        info = {"Id": "c" * 64, "Config": {"Labels": {DRIVER.LABEL: lab.identity}},
                "Mounts": [{"Type": "volume", "Name": volume, "Destination": "/var/lib/postgresql/data"},
                           {"Type": "bind", "Source": "/private/key", "Destination": "/client"}]}
        calls, removed = [], False
        def docker(*args, **_kwargs):
            nonlocal removed
            calls.append(args)
            stdout, code = "", 0
            if args == ("inspect", "owned-container"):
                stdout = json.dumps([info])
            elif args == ("volume", "inspect", volume):
                stdout = json.dumps([{"Name": volume, "Labels": None, "Driver": "local"}])
            elif args == ("rm", "-f", "-v", "owned-container"):
                removed = True
            elif args == ("network", "ls", "-q"):
                stdout = "retained-network\n"
            elif args == ("image", "ls", "-q", "--no-trunc"):
                stdout = "retained-image\n"
            elif args == ("volume", "ls", "-q"):
                stdout = "retained-named-volume\n" + ("" if removed else volume + "\n")
            elif args == ("ps", "-aq"):
                stdout = "" if removed else "owned-container\n"
            else:
                self.fail("Unexpected Docker command: " + repr(args))
            return subprocess.CompletedProcess(args, code, stdout, "")
        lab.docker = docker
        for name in ("bundle", "server", "client"):
            (self.work / name).mkdir()
            (self.work / name / "private-key-fixture").write_text("discard me")
        with redirect_stdout(io.StringIO()):
            lab.cleanup()
        metadata = json.loads((self.work / "cleanup-ownership.json").read_text())
        recorded = metadata["containers"]["owned-container"]
        self.assertEqual(recorded["id"], info["Id"])
        self.assertEqual(recorded["volumes"][0]["name"], volume)
        self.assertEqual(recorded["volumes"][0]["owner_container_id"], info["Id"])
        self.assertEqual(recorded["volumes"][0]["owner_run"], lab.identity)
        self.assertIn(("rm", "-f", "-v", "owned-container"), calls)
        self.assertFalse(any(args[:2] in (("volume", "rm"), ("image", "rm")) for args in calls))
        self.assertFalse(any((self.work / name).exists() for name in ("bundle", "server", "client")))

    def test_changed_container_label_is_never_removed(self):
        lab = DRIVER.ReceiverTest.__new__(DRIVER.ReceiverTest)
        lab.identity, lab.work, lab.ownership, lab.events = "ab" * 8, self.work, {}, []
        lab.containers, lab.network_created, lab.baseline = ["foreign"], False, {}
        calls = []
        def docker(*args, **_kwargs):
            calls.append(args)
            return subprocess.CompletedProcess(args, 0, json.dumps([{"Config": {"Labels": {DRIVER.LABEL: "another-run"}}}]), "")
        lab.docker = docker
        with self.assertRaisesRegex(RuntimeError, "ownership changed"):
            lab.cleanup()
        self.assertFalse(any(args[0] == "rm" for args in calls))

    def test_cleanup_failure_is_reported_on_stderr_and_in_result(self):
        def fail_cleanup():
            raise RuntimeError("simulated owned-volume cleanup failure")
        lab = SimpleNamespace(work=self.work, events=[], preflight=lambda: None, inputs=lambda: None,
                              start=lambda: None, receiver_checks=lambda: None, busybox_checks=lambda: None,
                              cleanup=fail_cleanup)
        stderr = io.StringIO()
        with patch.object(DRIVER, "ReceiverTest", return_value=lab), patch.object(DRIVER.sys, "argv", ["test-receiver.py", "--disposable-vm"]), patch.object(DRIVER.signal, "signal"), redirect_stderr(stderr), redirect_stdout(io.StringIO()):
            self.assertEqual(DRIVER.main(), 1)
        self.assertIn("FAIL: cleanup: simulated owned-volume cleanup failure", stderr.getvalue())
        result = json.loads((self.work / "result.json").read_text())
        self.assertEqual(result["status"], "failed")
        self.assertIn("cleanup:", result["error"])


if __name__ == "__main__":
    unittest.main()
