#!/usr/bin/env python3
"""Alert collection tests using temporary fixtures only, no live inventory or Docker."""

import io
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts/alerts"))
import collector
import node_probe


def member(primary, lsn, system="701"):
    return {"core": True, "probe": json.dumps({
        "disk_free_bytes": 123, "traffic": {"in_bytes": 2, "out_bytes": 4, "epoch": "12:34"},
        "sql": {"system_id": system, "lsn": lsn, "primary": primary, "sync_ready": False,
                "databases": {"app": {"bytes": 524, "connections": 3, "waiting": 1}}},
    })}


class CollectorTests(unittest.TestCase):
    def test_partial_outage_and_fresh_private_sample(self):
        paths = []

        def playbook(args, **kwargs):
            self.assertEqual(args[:3], ["ansible-playbook", "-i", "/fixture.yml"])
            self.assertEqual(kwargs["stdout"], subprocess.DEVNULL)
            self.assertEqual(kwargs["stderr"], subprocess.DEVNULL)
            self.assertGreater(kwargs["timeout"], 0)
            path = Path(kwargs["env"]["HA_ALERT_SAMPLE"])
            self.assertFalse(path.exists())
            paths.append(path)
            path.write_text(json.dumps({"pg01": member(True, 2**50 + 17),
                                        "pg02": member(False, 2**50),
                                        "pg03": {"core": False, "probe": ""}}))

        with patch.object(collector.subprocess, "run", side_effect=playbook):
            for _ in range(2):
                nodes = collector.collect("/fixture.yml", ROOT)["nodes"]
                self.assertFalse(paths[-1].parent.exists())
        self.assertNotEqual(paths[0], paths[1])
        self.assertFalse(nodes["pg01"]["sync_ready"])
        self.assertEqual(nodes["pg01"]["databases"]["app"]["waiting"], 1)
        self.assertEqual(nodes["pg02"]["lag_bytes"], 17)
        self.assertFalse(nodes["pg03"]["up"])
        self.assertIsNone(nodes["pg03"]["primary"])
        self.assertIsNone(nodes["pg03"]["disk_free_bytes"])
        self.assertIsNone(nodes["pg03"]["lag_bytes"])

    def test_ambiguous_or_unrelated_systems_have_no_lag_estimate(self):
        for other in (member(True, 123), member(False, 1, "702"), member(False, None)):
            nodes = collector.normalize({"pg01": member(True, 100), "pg02": other})["nodes"]
            self.assertIsNone(nodes["pg02"]["lag_bytes"])
        self.assertIsNone(collector.normalize({"pg01": member(False, 42)})["nodes"]["pg01"]["lag_bytes"])

    def test_all_members_unreachable_is_distinct_from_missing_inventory(self):
        raw = {host: {"core": True, "probe": ""} for host in ("pg01", "pg02", "pg03")}
        nodes = collector.normalize(raw)["nodes"]
        self.assertEqual(set(nodes), set(raw))
        self.assertFalse(any(node["up"] for node in nodes.values()))
        with self.assertRaises(ValueError):
            collector.normalize({})

    def test_no_untrusted_fields_or_raw_errors_in_results(self):
        bad = {"primary": True, "databases": {"bad\nname": {"bytes": 1, "connections": 1, "waiting": 0},
                                               "app": {"bytes": -2, "connections": 1, "waiting": 0}}}
        sample = {"disk_free_bytes": True, "sql": bad, "error": "private diagnostic"}
        row = {"core": True, "probe": json.dumps(sample)}
        nodes = collector.normalize({"pg01": row, "pg02": {"core": True, "probe": "private diagnostic"}})["nodes"]
        self.assertIsNone(nodes["pg01"]["disk_free_bytes"])
        self.assertEqual(nodes["pg01"]["databases"], {})
        self.assertFalse(nodes["pg02"]["up"])
        self.assertNotIn("private diagnostic", str(nodes))
        with patch.object(collector.subprocess, "run", side_effect=subprocess.TimeoutExpired("private diagnostic", 1)):
            with self.assertRaises(RuntimeError) as error:
                collector.collect("/fixture.yml", ROOT)
        self.assertNotIn("private diagnostic", str(error.exception))

    @unittest.skipUnless(shutil.which("ansible-playbook"), "Ansible is available in the tools image")
    def test_playbook_with_local_fixture_hosts(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "ansible").mkdir()
            (root / "scripts/alerts").mkdir(parents=True)
            for filename in ("ansible/ansible.cfg", "ansible/alerts.yml"):
                shutil.copyfile(ROOT / filename, root / filename)
            (root / "scripts/alerts/node_probe.py").write_text(
                "import sys\nif sys.argv[-2:]==['core','app']: print(" + repr(member(True, 21)["probe"]) + ")\n")
            inventory = root / "fixture.yml"
            inventory.write_text(json.dumps({"all": {
                "vars": {"ansible_connection": "local", "ansible_become": False, "cluster_name": "fixture",
                         "data_mount": "/placeholder", "data_root": "/placeholder/test"},
                "children": {"pg_nodes": {"children": {"core_nodes": {"hosts": {"pg01": {}}},
                                                       "replica_nodes": {"hosts": {"pg02": {}}}}}},
            }}))
            nodes = collector.collect(str(inventory), root, ["app"])["nodes"]
            self.assertTrue(nodes["pg01"]["primary"])
            self.assertFalse(nodes["pg02"]["core"])
            self.assertFalse(nodes["pg02"]["up"])


class ProbeTests(unittest.TestCase):
    def test_queries_only_named_databases_under_monitor_role(self):
        options = node_probe.options("app,app_test")
        self.assertIn("-c role=pg_monitor", options)
        self.assertIn("default_transaction_read_only=on", options)
        self.assertIn("ha_alerts.databases=app,app_test", options)
        with self.assertRaises(ValueError):
            node_probe.options("app -c role=postgres")

    def test_mismatched_disk_or_marker_never_executes_sql(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            data = root / "data"
            (data / "postgres").mkdir(parents=True)
            (data / "postgres/PG_VERSION").write_text("17")
            (root / ".one-postgres-ha-cluster").write_text("fixture")
            (data / ".one-postgres-ha-cluster").write_text("wrong")
            with patch.object(node_probe, "run") as run, patch.object(node_probe, "database") as query:
                for target in ("/", str(root)):
                    run.return_value = json.dumps({"filesystems": [
                        {"source": "/dev/fixture", "fstype": "ext4", "target": target}]})
                    self.assertEqual(node_probe.probe(root, root, data, "fixture", "core"), {})
                query.assert_not_called()
                (data / ".one-postgres-ha-cluster").write_text("fixture")
                with patch.object(node_probe.os, "statvfs", create=True) as statvfs:
                    statvfs.return_value.f_bavail, statvfs.return_value.f_frsize = 7, 4096
                    self.assertEqual(node_probe.free_space(root, root, data, "fixture"), 7 * 4096)

    def test_bind_guard_and_read_only_query(self):
        with patch.object(node_probe, "container_root", return_value=ROOT), \
                patch.object(Path, "samefile", return_value=False) as same, patch.object(node_probe, "run") as run:
            with self.assertRaises(ValueError):
                node_probe.database(ROOT, ROOT)
            run.assert_not_called()
            same.return_value = True
            run.return_value = "{}"
            node_probe.database(ROOT, ROOT)
            command = run.call_args.args[1]
            self.assertIn("/usr/local/bin/pg-admin", command)
            self.assertIn("default_transaction_read_only=on", " ".join(command))
            self.assertIn("wait_event_type = 'Lock'", command[-1])
            self.assertIn("pid <> pg_backend_pid()", command[-1])

    def test_only_write_frontend_counts_and_only_show_stat_sent(self):
        rows = (b"# pxname,svname,bin,bout,\nlocal_readiness,FRONTEND,5,6,\n"
                b"postgres_write,BACKEND,100,200,\npostgres_write,FRONTEND,11,22,\n")
        with patch.object(node_probe, "container_root") as path, \
                patch.object(node_probe.socket, "AF_UNIX", 1, create=True), \
                patch.object(node_probe.socket, "socket") as sock:
            stamp = (path.return_value / "run/haproxy/admin.sock").stat.return_value
            stamp.st_ino, stamp.st_ctime_ns = 12, 34
            client = sock.return_value.__enter__.return_value
            client.makefile.return_value = io.BytesIO(rows)
            self.assertEqual(node_probe.traffic(ROOT), {"in_bytes": 11, "out_bytes": 22, "epoch": "12:34"})
            client.sendall.assert_called_once_with(b"show stat\n")

    def test_sql_timeout_keeps_independent_disk_and_proxy_evidence(self):
        with patch.object(node_probe, "free_space", return_value=12), \
                patch.object(node_probe, "database", side_effect=subprocess.TimeoutExpired("psql", 10)), \
                patch.object(node_probe, "traffic", return_value=None):
            self.assertEqual(node_probe.probe(ROOT, ROOT, ROOT, "fixture", "core"),
                             {"disk_free_bytes": 12, "traffic": None})


if __name__ == "__main__":
    unittest.main()
