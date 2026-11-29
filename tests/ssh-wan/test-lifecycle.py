#!/usr/bin/env python3
"""Exercise local lifecycle boundaries without Docker, root or a deployed host."""
from __future__ import annotations

from contextlib import redirect_stdout, nullcontext
import copy
import hashlib
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
from ssh_wan import lifecycle  # noqa: E402
REAL_OPERATION_LOCK = lifecycle.operation_lock


class LifecycleBoundaryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(prefix="pgw-lifecycle-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.bundle = self.root / "export"
        self.target = self.root / "installed"
        self.bundle.mkdir()
        self.instance = "0123456789abcdef"
        self.metadata = {"schema_version": 1, "kind": "node", "name": "home",
                         "instance_id": self.instance, "configuration_sha256": "a" * 64,
                         "node": {"architecture": "arm64"},
                         "destination": f"/opt/one-postgres-ha-wan/{self.instance}/node-home"}
        self.contents = {"docker-compose.yml": b'{"services":{}}\n',
                         "secrets/replication-password": b"test-secret-only\n",
                         "security/sshd/public-keys/home-to-cloud.pub": b"test-public-key\n",
                         "known_hosts": b"test-verified-host\n",
                         ".instance.json": b'{"node":"home"}\n'}
        self.export(self.bundle, self.metadata, self.contents)
        self.real_path = Path
        self.lock = mock.patch.object(lifecycle, "operation_lock", return_value=nullcontext()).start()
        self.addCleanup(mock.patch.stopall)

    def export(self, directory: Path, metadata: dict, contents: dict) -> None:
        directory.mkdir(exist_ok=True)
        for relative, content in contents.items():
            path = directory / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
        metadata["files"] = {relative: hashlib.sha256(content).hexdigest()
                             for relative, content in contents.items()}
        (directory / "export.json").write_text(json.dumps(metadata), encoding="utf-8")

    def install_receipt(self, kind: str | None = None) -> None:
        if kind is not None:
            self.metadata["kind"] = kind
            self.metadata["destination"] = f"/opt/one-postgres-ha-wan/{self.instance}/{kind}-home"
            self.export(self.bundle, self.metadata, self.contents)
        self.export(self.target, self.metadata, self.contents)
        (self.target / ".deployment.json").write_text(json.dumps({key: self.metadata[key] for key in
            ("instance_id", "name", "kind", "configuration_sha256")}), encoding="utf-8")
        data = self.target / "data/postgres/PG_VERSION"
        data.parent.mkdir(parents=True)
        data.write_text("17\n", encoding="utf-8")

    def redirected_path(self, value: object) -> Path:
        # The application still validates its fixed /opt namespace; only this
        # constructor's selected destination is redirected to test-owned storage.
        return self.target if str(value) == self.metadata["destination"] else self.real_path(value)

    def preview(self, bundle: Path, command: str, purge: bool = False) -> dict:
        stream = io.StringIO()
        with mock.patch.object(lifecycle, "Path", side_effect=self.redirected_path), \
                mock.patch.object(lifecycle, "run") as run, \
                mock.patch.object(lifecycle, "docker") as docker, \
                mock.patch.object(lifecycle, "stage_export") as stage, redirect_stdout(stream):
            self.assertEqual(lifecycle.operate(bundle, command, purge=purge), 0)
            run.assert_not_called()
            docker.assert_not_called()
            stage.assert_not_called()
        return json.loads(stream.getvalue())

    def test_first_install_and_installed_export_previews_are_read_only(self) -> None:
        fresh = self.preview(self.bundle, "install")
        self.assertEqual(fresh["status"], "preview")
        self.assertEqual(fresh["required_confirmation"], "INSTALL-" + self.instance)
        self.assertFalse(self.target.exists())
        self.install_receipt()
        before = (self.target / "data/postgres/PG_VERSION").read_bytes()
        installed = self.preview(self.target, "uninstall", purge=True)
        self.assertEqual(installed["data"], "purge")
        self.assertFalse(installed["host_modified"])
        self.assertEqual(installed["required_confirmation"], "PURGE-" + self.instance)
        self.assertEqual((self.target / "data/postgres/PG_VERSION").read_bytes(), before)

    def test_node_service_gates_compose_after_firewall_on_daemon_restart(self) -> None:
        self.target.mkdir()
        unit = self.root / "pgha-wan.service"
        with mock.patch.object(lifecycle, "ownership_files"), mock.patch.object(lifecycle, "ensure_network"), \
                mock.patch.object(lifecycle, "systemd_unit", return_value=unit), \
                mock.patch.object(lifecycle, "run") as run, mock.patch.object(lifecycle, "docker") as docker:
            lifecycle.node_install(self.metadata, self.target)
        text = unit.read_text()
        self.assertIn("PartOf=docker.service", text)
        self.assertLess(text.index("--apply"), text.index("--check"))
        self.assertLess(text.index("--check"), text.index(" up -d"))
        run.assert_any_call(["systemctl", "restart", unit.name])
        docker.assert_called_once_with(self.metadata, self.target, "config", "--quiet")

    def test_apply_is_serialized_after_validation(self) -> None:
        with mock.patch.object(lifecycle.sys, "platform", "linux"), \
                mock.patch.object(lifecycle.os, "geteuid", return_value=0, create=True), \
                mock.patch.object(lifecycle, "_operate", return_value=0) as apply:
            self.assertEqual(lifecycle.operate(self.bundle, "install", apply=True,
                                              confirm="INSTALL-" + self.instance), 0)
        self.lock.assert_called_once()
        apply.assert_called_once()

    @unittest.skipUnless(sys.platform == "linux" and getattr(__import__("os"), "geteuid", lambda: -1)() == 0,
                         "Actual flock receipt verification requires a Linux root test container")
    def test_actual_lock_refuses_a_second_open_of_the_same_instance(self) -> None:
        with mock.patch.object(lifecycle, "LOCK_ROOT", self.root):
            with REAL_OPERATION_LOCK(self.metadata):
                with self.assertRaisesRegex(ValueError, "Another operation"):
                    with REAL_OPERATION_LOCK(self.metadata):
                        self.fail("Concurrent operation obtained the same instance lock")
            with REAL_OPERATION_LOCK(self.metadata):
                pass

    def test_immutable_credentials_cannot_rotate_before_staging(self) -> None:
        self.install_receipt()
        for relative in ("secrets/replication-password", "security/sshd/public-keys/home-to-cloud.pub",
                         "known_hosts", ".instance.json"):
            with self.subTest(relative=relative):
                changed = dict(self.contents)
                changed[relative] = b"a-different-identity\n"
                self.export(self.bundle, copy.deepcopy(self.metadata), changed)
                with mock.patch.object(lifecycle, "Path", side_effect=self.redirected_path), \
                        mock.patch.object(lifecycle, "stage_export") as stage, \
                        mock.patch.object(lifecycle, "node_preflight") as preflight, \
                        mock.patch.object(lifecycle, "run") as run:
                    with self.assertRaisesRegex(ValueError, "Credentials differ"):
                        lifecycle.operate(self.bundle, "install", apply=True,
                                          confirm="INSTALL-" + self.instance)
                    stage.assert_not_called()
                    preflight.assert_not_called()
                    run.assert_not_called()
                self.assertEqual((self.target / relative).read_bytes(), self.contents[relative])

    def test_unknown_export_files_and_changed_receipt_are_refused(self) -> None:
        (self.bundle / "unlisted-private-backup").write_text("preserve", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "Unknown files"):
            lifecycle.read_export(self.bundle)
        self.install_receipt()
        (self.target / ".deployment.json").write_text('{"instance_id":"different"}', encoding="utf-8")
        with mock.patch.object(lifecycle, "Path", side_effect=self.redirected_path):
            with self.assertRaisesRegex(ValueError, "Installed identity differs"):
                lifecycle.read_export(self.target)

    def network_spec(self) -> tuple[dict, dict]:
        spec = {"name": "pgw-test-home", "driver": "bridge",
                "driver_opts": {"com.docker.network.bridge.enable_icc": "false"},
                "ipam": {"config": [{"subnet": "172.29.61.0/24", "gateway": "172.29.61.1"}]},
                "labels": {"io.one-postgres-ha.ssh-wan": self.instance,
                           "io.one-postgres-ha.node": "home"}}
        self.target.mkdir(exist_ok=True)
        (self.target / "network-spec.json").write_text(json.dumps(spec), encoding="utf-8")
        inspected = {"Name": spec["name"], "Driver": "bridge", "Options": spec["driver_opts"],
                     "IPAM": {"Config": [{"Subnet": "172.29.61.0/24", "Gateway": "172.29.61.1"}]},
                     "Labels": spec["labels"], "EnableIPv6": False, "Containers": {}}
        return spec, inspected

    def test_correct_existing_docker_network_is_reused_without_mutation(self) -> None:
        _, inspected = self.network_spec()
        result = subprocess.CompletedProcess([], 0, json.dumps([inspected]), "")
        with mock.patch.object(lifecycle.subprocess, "run", return_value=result) as inspect, \
                mock.patch.object(lifecycle, "run") as run:
            lifecycle.ensure_network(self.target)
            self.assertEqual(inspect.call_count, 1)
            run.assert_not_called()

    def test_foreign_or_changed_docker_network_is_not_adopted(self) -> None:
        _, inspected = self.network_spec()
        for mutate in (lambda item: item["Labels"].update({"io.one-postgres-ha.ssh-wan": "foreign"}),
                       lambda item: item["IPAM"]["Config"][0].update(Gateway="172.29.61.2"),
                       lambda item: item.update(EnableIPv6=True)):
            candidate = copy.deepcopy(inspected)
            mutate(candidate)
            result = subprocess.CompletedProcess([], 0, json.dumps([candidate]), "")
            with mock.patch.object(lifecycle.subprocess, "run", return_value=result), \
                    mock.patch.object(lifecycle, "run") as run:
                with self.assertRaises(ValueError):
                    lifecycle.ensure_network(self.target)
                run.assert_not_called()

    def test_foreign_network_attachment_preserves_services_and_firewall(self) -> None:
        self.install_receipt()
        _, inspected = self.network_spec()
        inspected["Containers"] = {"foreign-container": {"Name": "not-this-instance"}}
        result = subprocess.CompletedProcess([], 0, json.dumps([inspected]), "")
        with mock.patch.object(lifecycle, "Path", side_effect=self.redirected_path), \
                mock.patch.object(lifecycle.sys, "platform", "linux"), \
                mock.patch.object(lifecycle.os, "geteuid", return_value=0, create=True), \
                mock.patch.object(lifecycle.subprocess, "run", return_value=result), \
                mock.patch.object(lifecycle, "run", return_value='[{"Config":{"Labels":{}}}]') as run, \
                mock.patch.object(lifecycle, "docker") as docker, \
                mock.patch.object(lifecycle, "remove_network") as remove:
            with self.assertRaisesRegex(ValueError, "Unexpected network attachment"):
                lifecycle.operate(self.bundle, "uninstall", apply=True,
                                  confirm="UNINSTALL-" + self.instance)
            self.assertEqual(run.call_args_list, [mock.call(["docker", "inspect", "foreign-container"], True)])
            docker.assert_not_called()
            remove.assert_not_called()
        self.assertTrue((self.target / "data/postgres/PG_VERSION").is_file())

    def test_nested_mounts_prevent_purge_even_after_scoped_service_stop(self) -> None:
        self.install_receipt("gateway")
        for mounted in (self.target, self.target / "data/postgres"):
            with self.subTest(mount=str(mounted)):
                def run(arguments: list[str], capture: bool = False) -> str:
                    if arguments[0] == "findmnt":
                        return json.dumps({"filesystems": [{"target": str(mounted)}]})
                    self.assertEqual(arguments, ["sh", str(self.target / "gateway-install.sh"), "--remove"])
                    return ""
                with mock.patch.object(lifecycle, "Path", side_effect=self.redirected_path), \
                        mock.patch.object(lifecycle.sys, "platform", "linux"), \
                        mock.patch.object(lifecycle.os, "geteuid", return_value=0, create=True), \
                        mock.patch.object(lifecycle, "run", side_effect=run), \
                        mock.patch.object(lifecycle.shutil, "rmtree") as remove:
                    with self.assertRaisesRegex(ValueError, "Nested mounts"):
                        lifecycle.operate(self.bundle, "uninstall", apply=True, purge=True,
                                          confirm="PURGE-" + self.instance)
                    remove.assert_not_called()
                self.assertEqual((self.target / "data/postgres/PG_VERSION").read_text(), "17\n")

    def test_normal_uninstall_preserves_data_and_export_identity(self) -> None:
        self.install_receipt("gateway")
        stream = io.StringIO()
        with mock.patch.object(lifecycle, "Path", side_effect=self.redirected_path), \
                mock.patch.object(lifecycle.sys, "platform", "linux"), \
                mock.patch.object(lifecycle.os, "geteuid", return_value=0, create=True), \
                mock.patch.object(lifecycle, "run", return_value="") as run, \
                mock.patch.object(lifecycle.shutil, "rmtree") as remove, redirect_stdout(stream):
            self.assertEqual(lifecycle.operate(self.bundle, "uninstall", apply=True,
                                              confirm="UNINSTALL-" + self.instance), 0)
            self.assertEqual(run.call_args_list, [mock.call(["sh", str(self.target / "gateway-install.sh"), "--remove"])])
            remove.assert_not_called()
        self.assertFalse(json.loads(stream.getvalue())["data_purged"])
        self.assertEqual((self.target / "data/postgres/PG_VERSION").read_text(), "17\n")
        self.assertTrue((self.target / ".deployment.json").is_file())

    def test_purge_requires_symlink_safe_python_and_instance_confirmation(self) -> None:
        self.install_receipt("gateway")
        with mock.patch.object(lifecycle, "Path", side_effect=self.redirected_path), \
                mock.patch.object(lifecycle.sys, "platform", "linux"), \
                mock.patch.object(lifecycle.os, "geteuid", return_value=0, create=True), \
                mock.patch.object(lifecycle, "run", return_value='{"filesystems":[]}') as run, \
                mock.patch.object(lifecycle.shutil, "rmtree") as remove:
            with self.assertRaisesRegex(ValueError, "Explicit instance-specific confirmation"):
                lifecycle.operate(self.bundle, "uninstall", apply=True, purge=True, confirm="PURGE-other")
            run.assert_not_called()
            remove.avoids_symlink_attacks = False
            with self.assertRaisesRegex(ValueError, "safely remove"):
                lifecycle.operate(self.bundle, "uninstall", apply=True, purge=True,
                                  confirm="PURGE-" + self.instance)
            remove.assert_not_called()
        self.assertTrue(self.target.is_dir())


if __name__ == "__main__":
    unittest.main()
