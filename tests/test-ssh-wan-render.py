#!/usr/bin/env python3
"""No Docker or site credentials: verify the generated WAN security boundary."""

from __future__ import annotations

import copy
import hashlib
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from ssh_wan.credentials import prepare_secrets  # noqa: E402
from ssh_wan.node import render_node  # noqa: E402


def fixture() -> dict:
    nodes = []
    for number in (1, 2, 3):
        base = f"172.29.{60 + number}"
        nodes.append({"id": number, "name": f"node{number}", "zone": "cloud" if number == 2 else "home",
                      "architecture": "amd64" if number == 2 else "arm64", "host_ip": f"192.0.2.{10 + number}",
                      "gateway_ip": f"{base}.1" if number == 2 else "192.0.2.1",
                      "bridge": {"subnet": f"{base}.0/24", "gateway": f"{base}.1", "postgres": f"{base}.10", "etcd": f"{base}.11", "health": f"{base}.12"},
                      "ports": {"postgres": 54330 + number, "health": 58080 + number, "etcd_client": 23790 + number, "etcd_peer": 23890 + number}})
    return {"instance_id": "0123456789abcdef", "cluster_name": "pg-wan-test", "nodes": nodes}


class RenderFixture(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(prefix="pg-wan-render-")
        self.output = Path(self.temporary.name)
        self.plan = fixture()

    def tearDown(self) -> None:
        self.temporary.cleanup()


class NodeRenderTests(RenderFixture):
    def render(self, number: int) -> tuple[Path, dict, dict]:
        node = self.plan["nodes"][number - 1]
        render_node(self.plan, node, self.output)
        directory = self.output / "nodes" / node["name"]
        return directory, json.loads((directory / "docker-compose.yml").read_text()), json.loads((directory / "config/patroni.yml").read_text())

    def test_bridge_isolation_and_no_public_cloud_bind(self) -> None:
        for number in (1, 2, 3):
            directory, compose, _ = self.render(number)
            for service in compose["services"].values():
                self.assertNotIn("network_mode", service)
                self.assertTrue(service["read_only"])
                self.assertEqual(service["restart"], "on-failure:5")
                self.assertEqual(service["cap_drop"], ["ALL"])
                self.assertEqual(service["labels"]["io.one-postgres-ha.ssh-wan"], self.plan["instance_id"])
                self.assertEqual(service["labels"]["io.one-postgres-ha.node"], f"node{number}")
                self.assertNotIn("/var/run/docker.sock", json.dumps(service))
                if number == 2:
                    for port in service["ports"]:
                        self.assertIn(port.split(":")[0], ["127.0.0.1", "172.29.62.1"])
            network = json.loads((directory / "network-spec.json").read_text())
            self.assertEqual(compose["networks"]["cluster"], {"external": True, "name": network["name"]})
            self.assertEqual(network["driver_opts"]["com.docker.network.bridge.enable_icc"], "false")
            self.assertEqual(network["driver_opts"]["com.docker.network.bridge.name"], f"pgw01234567{number}")
            self.assertIn(self.plan["instance_id"][:8], compose["name"])
            self.assertEqual(compose["services"]["postgres"]["environment"]["PGHOST"], "/run/postgresql")
            self.assertIn("PGHOST=/run/postgresql", (directory / ".env").read_text())

    def test_tcp_admin_and_rewind_cannot_enter_home_pg(self) -> None:
        _, _, patroni = self.render(1)
        hba = patroni["postgresql"]["pg_hba"]
        self.assertTrue(patroni["postgresql"]["use_unix_socket"])
        self.assertTrue(patroni["postgresql"]["use_unix_socket_repl"])
        self.assertIn("local replication replicator scram-sha-256", hba)
        self.assertEqual(hba[0], "local all postgres peer")
        self.assertLess(hba.index("host all postgres 0.0.0.0/0 reject"), hba.index("host all all 0.0.0.0/0 reject"))
        self.assertIn("host all rewind_user 0.0.0.0/0 reject", hba)
        self.assertIn("host all replicator 0.0.0.0/0 reject", hba)
        self.assertNotIn("rewind", patroni["postgresql"]["authentication"])
        self.assertFalse(patroni["bootstrap"]["dcs"]["postgresql"]["use_pg_rewind"])
        self.assertFalse(patroni["postgresql"]["remove_data_directory_on_diverged_timelines"])

    def test_all_nodes_allow_only_physical_replication_over_tcp(self) -> None:
        for number in (1, 2, 3):
            _, _, patroni = self.render(number)
            node = self.plan["nodes"][number - 1]
            hba = patroni["postgresql"]["pg_hba"]
            network_grants = [rule for rule in hba if rule.split()[0].startswith("host")
                              and rule.split()[-1] != "reject"]
            self.assertEqual(network_grants,
                             [f"host replication replicator {node['bridge']['subnet']} scram-sha-256",
                              f"host replication replicator {node['gateway_ip']}/32 scram-sha-256"])
            self.assertIn("host all all 0.0.0.0/0 reject", hba)
            self.assertIn("host all all ::0/0 reject", hba)
            self.assertTrue(patroni["postgresql"]["use_unix_socket"])
            self.assertTrue(patroni["postgresql"]["use_unix_socket_repl"])

    def test_embedded_dns_never_inherits_the_host_resolver(self) -> None:
        for number in (1, 2, 3):
            _, compose, _ = self.render(number)
            for service in compose["services"].values():
                self.assertEqual(service["dns"], ["127.0.0.1"])
                self.assertEqual(service["dns_search"], ["."])
                self.assertEqual(service["dns_opt"], ["timeout:1", "attempts:1"])
            for service in ("postgres", "etcd"):
                self.assertEqual(set(compose["services"][service]["extra_hosts"]),
                                 {f"node{peer}.pgha.test" for peer in (1, 2, 3)})

    def test_strict_sync_and_watchdog_are_not_silently_disabled(self) -> None:
        _, _, patroni = self.render(2)
        self.assertTrue(patroni["bootstrap"]["dcs"]["synchronous_mode"])
        self.assertTrue(patroni["bootstrap"]["dcs"]["synchronous_mode_strict"])
        self.assertEqual(patroni["bootstrap"]["dcs"]["synchronous_node_count"], 1)
        self.assertEqual(patroni["watchdog"]["mode"], "required")
        self.assertTrue(patroni["bootstrap"]["dcs"]["check_timeline"])

    def test_health_proxy_has_only_fixed_read_paths(self) -> None:
        directory, compose, _ = self.render(1)
        text = (directory / "config/health.cfg").read_text()
        self.assertIn("acl allowed_method method GET HEAD", text)
        self.assertIn("deny deny_status 403 unless allowed_method allowed_path", text)
        self.assertIn("server patroni 172.29.61.10:8008", text)
        self.assertNotIn("/config", text)
        self.assertNotIn("/restart", text)
        self.assertNotIn("/switchover", text)
        self.assertFalse(any(":8008:" in port for service in compose["services"].values() for port in service["ports"]))

    def test_own_and_peer_addresses_and_tls_names(self) -> None:
        directory, compose, _ = self.render(1)
        self.assertEqual(compose["services"]["postgres"]["extra_hosts"], {"node1.pgha.test": "172.29.61.1", "node2.pgha.test": "192.0.2.1", "node3.pgha.test": "192.0.2.1"})
        etcd = json.loads((directory / "config/etcd.yml").read_text())
        self.assertEqual(etcd["initial-advertise-peer-urls"], "https://node1.pgha.test:23891")
        self.assertTrue(etcd["peer-transport-security"]["client-cert-auth"])
        self.assertTrue(etcd["client-transport-security"]["client-cert-auth"])

    def test_all_bind_destinations_are_deduplicated(self) -> None:
        self.plan["nodes"][0]["host_ip"] = "172.29.61.1"
        _, compose, _ = self.render(1)
        for service in compose["services"].values():
            self.assertEqual(len(service["ports"]), len(set(service["ports"])))

    def test_render_is_repeatable_and_rejects_symlink(self) -> None:
        directory, compose, _ = self.render(1)
        self.render(1)
        self.assertEqual(json.loads((directory / "docker-compose.yml").read_text()), compose)
        target = directory / "config/etcd.yml"
        target.unlink()
        outside = self.output / "outside"
        outside.write_text("preserve")
        try:
            target.symlink_to(outside)
        except OSError:
            self.skipTest("Symlinks unavailable on this host")
        with self.assertRaises(ValueError):
            self.render(1)
        self.assertEqual(outside.read_text(), "preserve")


@unittest.skipUnless(shutil.which(os.environ.get("OPENSSL", "openssl")), "OpenSSL is required for certificate tests")
class CredentialTests(RenderFixture):
    def prepare(self) -> None:
        prepare_secrets(self.plan, self.output)

    def snapshot(self) -> dict:
        return {str(path.relative_to(self.output)): hashlib.sha256(path.read_bytes()).hexdigest() for path in self.output.rglob("*") if path.is_file()}

    def test_private_ca_and_minimum_node_secrets(self) -> None:
        self.prepare()
        admins, apis, replicas, keys = set(), set(), set(), set()
        for node in self.plan["nodes"]:
            directory = self.output / "nodes" / node["name"] / "secrets"
            admins.add(hashlib.sha256((directory / "postgres-password").read_bytes()).digest())
            apis.add(hashlib.sha256((directory / "patroni-api-password").read_bytes()).digest())
            replicas.add(hashlib.sha256((directory / "replication-password").read_bytes()).digest())
            keys.add(hashlib.sha256((directory / "etcd.key").read_bytes()).digest())
            self.assertFalse((directory / "ca.key").exists())
            self.assertEqual({p.name for p in directory.iterdir()}, {"ca.crt", "etcd.crt", "etcd.key", "patroni.crt", "patroni.key", "postgres-password", "replication-password", "rewind-password", "patroni-api-password"})
        self.assertEqual(len(admins), 3)
        self.assertEqual(len(apis), 3)
        self.assertEqual(len(keys), 3)
        self.assertEqual(len(replicas), 1)

    def test_repeat_preserves_every_credential(self) -> None:
        self.prepare()
        before = self.snapshot()
        self.prepare()
        self.assertEqual(before, self.snapshot())

    def test_tampered_secret_and_changed_layout_are_refused(self) -> None:
        self.prepare()
        changed = copy.deepcopy(self.plan)
        changed["nodes"][0]["host_ip"] = "192.0.2.99"
        with self.assertRaises(ValueError):
            prepare_secrets(changed, self.output)
        target = self.output / "nodes/node1/secrets/postgres-password"
        target.write_text("changed-test-value\n")
        with self.assertRaises(ValueError):
            self.prepare()
        self.assertEqual(target.read_text(), "changed-test-value\n")

    def test_partial_or_locked_credentials_are_not_reset(self) -> None:
        target = self.output / "controller/secrets/ca.key"
        target.parent.mkdir(parents=True)
        target.write_text("incomplete-test-key")
        with self.assertRaises(ValueError):
            self.prepare()
        self.assertEqual(target.read_text(), "incomplete-test-key")
        self.assertFalse((self.output / "controller/secrets/ca.crt").exists())
        lock = self.output / ".secrets.lock"
        lock.write_text("existing operation")
        with self.assertRaises(ValueError):
            self.prepare()
        self.assertEqual(lock.read_text(), "existing operation")


@unittest.skipUnless(shutil.which(os.environ.get("OPENSSL", "openssl")) and shutil.which(os.environ.get("SSH_KEYGEN", "ssh-keygen")), "OpenSSL and ssh-keygen are required")
class SSHCredentialTests(RenderFixture):
    def setUp(self) -> None:
        super().setUp()
        self.known = self.output / "verified_known_hosts"
        # Public fixture data is never used to establish a real SSH connection.
        self.known.write_text("cloud.example.test ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIBZ+a1XGU9apBWuKle9L8NIVPejxhHh1e8NxviCZM123\n")
        self.plan["tunnels"] = [
            {"name": f"node{origin}-node2-data", "home_node": origin, "peer_node": 2, "plane": "data",
             "ssh_host": "cloud.example.test", "ssh_port": 22, "endpoint_ips": ["192.0.2.12"], "local_uid": 65320,
             "source_known_hosts": str(self.known),
             "forwards": [{"direction": "R", "listen_ip": "172.29.62.1", "listen_port": 54330 + origin, "target_ip": f"192.0.2.{10 + origin}", "target_port": 54330 + origin}]}
            for origin in (1, 3)
        ]

    def test_keys_stay_home_and_remain_identical_on_repeat(self) -> None:
        prepare_secrets(self.plan, self.output)
        before = {str(path.relative_to(self.output)): hashlib.sha256(path.read_bytes()).hexdigest() for path in self.output.rglob("*") if path.is_file()}
        prepare_secrets(self.plan, self.output)
        after = {str(path.relative_to(self.output)): hashlib.sha256(path.read_bytes()).hexdigest() for path in self.output.rglob("*") if path.is_file()}
        self.assertEqual(before, after)
        for origin in (1, 3):
            gateway = self.output / "gateways" / f"node{origin}"
            self.assertTrue((gateway / "keys" / f"node{origin}-node2-data").is_file())
            self.assertTrue((gateway / "keys" / f"node{origin}-node2-data.pub").is_file())
            self.assertEqual((gateway / "known_hosts").read_text(), self.known.read_text())
        self.assertFalse((self.output / "gateways/node2").exists())
        self.assertFalse(any(path.name.startswith("node1-node2") for path in (self.output / "nodes/node2").rglob("*")))

    def test_source_host_key_rotation_requires_explicit_review(self) -> None:
        prepare_secrets(self.plan, self.output)
        self.known.write_text(self.known.read_text() + "other.example.test ssh-ed25519 changed-test-data\n")
        with self.assertRaises(ValueError):
            prepare_secrets(self.plan, self.output)


if __name__ == "__main__":
    unittest.main()
