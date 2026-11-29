#!/usr/bin/env python3
"""Test the input trust boundary and derived fixed SSH destinations."""

from __future__ import annotations

import copy
import json
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from fixture import raw_config  # noqa: E402
from ssh_wan.model import ConfigError, load_config, normalize_config  # noqa: E402


class ConfigurationBoundaryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(prefix="pgw-model-")
        self.addCleanup(self.temporary.cleanup)
        self.directory = Path(self.temporary.name)
        self.raw = raw_config(self.directory)

    def reject(self, config: dict) -> None:
        with self.assertRaises(ConfigError):
            normalize_config(config, self.directory)

    def test_explicit_experimental_and_cloud_trust_acknowledgements(self) -> None:
        for key in ("experimental", "trust_cloud_database"):
            for value in (False, None, "true", 1):
                with self.subTest(key=key, value=value):
                    candidate = copy.deepcopy(self.raw)
                    candidate[key] = value
                    self.reject(candidate)

    def test_only_fixed_local_and_reverse_mappings_are_derived(self) -> None:
        plan = normalize_config(self.raw, self.directory)
        self.assertEqual(len(plan["tunnels"]), 6)
        expected_edges = {(1, 2), (3, 2), (1, 3)}
        self.assertEqual({(t["home_node"], t["peer_node"]) for t in plan["tunnels"]}, expected_edges)
        self.assertEqual({t["plane"] for t in plan["tunnels"]}, {"data", "control"})
        for tunnel in plan["tunnels"]:
            source = plan["nodes"][tunnel["home_node"] - 1]
            peer = plan["nodes"][tunnel["peer_node"] - 1]
            target = peer["bridge"]["gateway"] if peer["zone"] == "cloud" else peer["host_ip"]
            expected = ({"postgres"} if tunnel["plane"] == "data"
                        else {"health", "etcd_client", "etcd_peer"})
            actual = set()
            for forward in tunnel["forwards"]:
                self.assertIn(forward["direction"], ("L", "R"))
                if forward["direction"] == "L":
                    self.assertEqual(forward["listen_ip"], source["gateway_ip"])
                    self.assertEqual(forward["target_ip"], target)
                    actual.update(k for k, v in peer["ports"].items() if v == forward["target_port"])
                else:
                    self.assertEqual(forward["listen_ip"], peer["gateway_ip"])
                    self.assertEqual(forward["target_ip"], source["host_ip"])
                    actual.update(k for k, v in source["ports"].items() if v == forward["target_port"])
                self.assertEqual(forward["listen_port"], forward["target_port"])
            self.assertEqual(actual, expected)

    def test_raw_input_cannot_add_forward_args_or_destinations(self) -> None:
        for value in ({"tunnels": []}, {"ProxyCommand": "touch escaped"},
                      {"forward_args": "-D 0.0.0.0:1080"}):
            candidate = copy.deepcopy(self.raw)
            candidate.update(value)
            self.reject(candidate)
        for key in ("forwards", "PermitOpen", "ssh_options"):
            candidate = copy.deepcopy(self.raw)
            candidate["ssh"]["cloud"][key] = "any"
            self.reject(candidate)

    def test_shell_fragments_and_wildcards_are_not_addresses(self) -> None:
        for invalid in ("*", "0.0.0.0", "127.0.0.1", "169.254.169.254", "192.0.2.11;id", "192.0.2.0/24"):
            candidate = copy.deepcopy(self.raw)
            candidate["nodes"][0]["host_ip"] = invalid
            self.reject(candidate)
        for invalid in ("-oProxyCommand=touch", "cloud.test;id", "$(id)", "cloud..test", "cloud\ntest"):
            candidate = copy.deepcopy(self.raw)
            candidate["ssh"]["cloud"]["host"] = invalid
            self.reject(candidate)

    def test_conflicting_and_ambiguous_node_identities_are_rejected(self) -> None:
        for mutation in (
            lambda c: c["nodes"][2].update(name="local"),
            lambda c: c["nodes"][2].update(host_ip=c["nodes"][0]["host_ip"]),
            lambda c: c["nodes"][2].update(bridge_subnet=c["nodes"][0]["bridge_subnet"]),
            lambda c: c["nodes"][0].update(host_ip="172.29.61.10"),
            lambda c: c["nodes"][0].update(gateway_ip=c["nodes"][0]["host_ip"]),
            lambda c: c["nodes"][0].update(zone="cloud"),
            lambda c: c["nodes"].pop(),
        ):
            candidate = copy.deepcopy(self.raw)
            mutation(candidate)
            self.reject(candidate)

    def test_identity_and_destination_hash_are_repeatable(self) -> None:
        first = normalize_config(self.raw, self.directory)
        second = normalize_config(copy.deepcopy(self.raw), self.directory)
        self.assertEqual(first, second)
        changed = copy.deepcopy(self.raw)
        changed["nodes"][2]["host_ip"] = "203.0.113.12"
        third = normalize_config(changed, self.directory)
        self.assertNotEqual(first["configuration_sha256"], third["configuration_sha256"])

    def test_json_duplicate_keys_are_rejected(self) -> None:
        config = self.directory / "duplicate.json"
        encoded = json.dumps(self.raw)
        config.write_text('{"experimental":false,' + encoded[1:], encoding="utf-8")
        with self.assertRaises(ConfigError):
            load_config(config)

    def test_nonlocal_root_and_unsafe_image_settings_are_rejected(self) -> None:
        for changes in ({"instance_id": "../escape"}, {"cluster_name": "../escape"},
                        {"tunnel_uid": 0}, {"tunnel_uid": True},
                        {"images": {"postgres": "postgres:latest"}},
                        {"images": {"postgres": "image; touch /escaped"}},
                        {"shared_buffers_mb": 512, "postgres_memory_mb": 512}):
            candidate = copy.deepcopy(self.raw)
            candidate.update(changes)
            self.reject(candidate)


if __name__ == "__main__":
    unittest.main(verbosity=2)
