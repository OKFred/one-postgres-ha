#!/usr/bin/env python3
"""Controller/export boundaries use temporary keys and documentation addresses only."""
from __future__ import annotations

from contextlib import redirect_stdout
import copy
import io
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
from ssh_wan import main, lifecycle
from ssh_wan.model import ConfigError, normalize_config, validate_plan
from fixture import raw_config


class ControllerTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.private = self.root / ".local/ssh-wan"
        self.private.mkdir(parents=True)
        self.addCleanup(patch.stopall)
        patch.object(main, "ROOT", self.root).start()
        patch.object(main, "PRIVATE", self.private).start()
        raw = raw_config(self.private)
        raw["ssh"]["remote"]["port"] = 22
        self.plan = normalize_config(raw, self.private)

    def test_private_path_rejects_traversal_and_other_projects(self):
        for path in (self.private / "../../other", self.root / "export", self.root / ".local"):
            with self.assertRaises(ConfigError):
                main.private_path(path)

    def test_derived_forwards_cannot_be_rewritten_in_saved_plan(self):
        self.assertEqual(validate_plan(self.plan), self.plan)
        bad = copy.deepcopy(self.plan)
        bad["tunnels"][0]["forwards"][0]["target_port"] = 22
        with self.assertRaises(ConfigError):
            validate_plan(bad)

    def test_boolean_schema_and_special_bridge_ranges_rejected(self):
        raw = raw_config(self.private)
        raw["schema_version"] = True
        with self.assertRaises(ConfigError):
            normalize_config(raw)
        for subnet in ("0.0.0.0/24", "240.0.0.0/24", "100.64.0.0/24"):
            raw["schema_version"] = 1
            raw["nodes"][0]["bridge_subnet"] = subnet
            with self.assertRaises(ConfigError):
                normalize_config(raw)

    def test_rendering_lock_rejects_concurrent_writer(self):
        output = self.private / "bundle"
        with main.rendering_lock(output):
            with self.assertRaises(FileExistsError):
                with main.rendering_lock(output):
                    self.fail("Concurrent rendering was allowed")
        self.assertFalse(output.with_name("bundle.render-lock").exists())

    @unittest.skipUnless(shutil.which(os.environ.get("OPENSSL", "openssl")) and shutil.which("ssh-keygen"), "OpenSSL and OpenSSH are required")
    def test_complete_render_export_and_preview_preserve_least_privilege(self):
        bundle = self.private / "bundle"
        main.render(self.plan, bundle)
        first = main.tree_files(bundle)
        main.render(self.plan, bundle)
        self.assertEqual(first, main.tree_files(bundle))
        cloud = self.private / "exports/cloud"
        main.export_bundle(bundle, "node", "cloud", cloud)
        metadata = lifecycle.read_export(cloud)
        self.assertEqual(metadata["node"]["zone"], "cloud")
        self.assertFalse(any(path.name == "ca.key" or path.parent.name == "keys" for path in cloud.rglob("*")))
        gateway = self.private / "exports/local"
        main.export_bundle(bundle, "gateway", "local", gateway)
        gateway_metadata = lifecycle.read_export(gateway)
        self.assertIn("INSTALL_ROOT=" + gateway_metadata["destination"], (gateway / "gateway.vars").read_text())
        self.assertIn(gateway_metadata["destination"], (gateway / "procd-ssh").read_text())
        self.assertTrue((gateway / "keys/local-cloud-data").is_file())
        self.assertFalse((gateway / "keys/remote-cloud-data").exists())
        self.assertFalse((gateway / "secrets/postgres-password").exists())
        with patch.object(lifecycle, "run", side_effect=AssertionError("Preview ran an external command")):
            with redirect_stdout(io.StringIO()) as output:
                self.assertEqual(lifecycle.operate(cloud, "uninstall", purge=True), 0)
        self.assertFalse(json.loads(output.getvalue())["host_modified"])
        (cloud / "unknown").write_text("never copy me")
        with self.assertRaises(ValueError):
            lifecycle.read_export(cloud)
        (bundle / "nodes/cloud/config/patroni.yml").write_text("changed")
        with self.assertRaisesRegex(ValueError, "Bundle files changed"):
            main.export_bundle(bundle, "node", "cloud", self.private / "bad-export")

    def test_incomplete_and_unsafe_export_rejected_before_creating_destination(self):
        bundle = self.private / "bundle"
        bundle.mkdir()
        main.write_json(bundle / "bundle.json", {"complete": False})
        for kind, name in (("node", "cloud"), ("node", "../../cloud"), ("other", "local")):
            with self.assertRaises(ValueError):
                main.export_bundle(bundle, kind, name, self.private / "not-created")
        self.assertFalse((self.private / "not-created").exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
