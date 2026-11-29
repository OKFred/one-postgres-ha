#!/usr/bin/env python3
"""Generated policies must enforce the home boundary, independent of cloud sshd."""

from __future__ import annotations

import copy
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "tests/ssh-wan"))
from ssh_wan.model import normalize_config
from ssh_wan.security import render_security
from fixture import raw_config


class SecurityRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.directory = Path(self.temporary.name)
        self.plan = normalize_config(raw_config(self.directory), self.directory)
        self.output = self.directory / "bundle"
        public = (self.directory / "known_hosts").read_text().split(" ", 1)[1]
        for tunnel in self.plan["tunnels"]:
            origin = self.plan["nodes"][tunnel["home_node"] - 1]
            keys = self.output / "gateways" / origin["name"] / "keys"
            keys.mkdir(parents=True, exist_ok=True)
            (keys / tunnel["name"]).write_text("private fixture marker\n")
            (keys / (tunnel["name"] + ".pub")).write_text(public)
        render_security(self.plan, self.output)

    def read(self, path):
        return (self.output / path).read_text()

    def test_render_is_repeatable_without_touching_private_key_material(self):
        before = {str(path.relative_to(self.output)): hashlib.sha256(path.read_bytes()).hexdigest()
                  for path in self.output.rglob("*") if path.is_file()}
        render_security(self.plan, self.output)
        after = {str(path.relative_to(self.output)): hashlib.sha256(path.read_bytes()).hexdigest()
                 for path in self.output.rglob("*") if path.is_file()}
        self.assertEqual(before, after)

    def test_node_bridge_rules_have_no_general_lan_or_original_direction_exception(self):
        for node in self.plan["nodes"]:
            policy = self.read(f"security/{node['name']}/rules.v4")
            self.assertIn("--ctdir REPLY", policy)
            self.assertNotIn("-d 0.0.0.0", policy)
            self.assertNotIn("--dport 22", policy)
            self.assertNotIn("--dport 9090", policy)
            self.assertNotIn("--dport 445", policy)
            self.assertIn(f"-s {node['bridge']['postgres']}/32 -d {node['bridge']['etcd']}/32 -p tcp --dport 2379", policy)
            self.assertIn(f"-s {node['bridge']['health']}/32 -d {node['bridge']['postgres']}/32 -p tcp --dport 8008", policy)
            for line in policy.splitlines():
                if "--ctstate" in line:
                    self.assertIn("--ctdir REPLY", line)
                if line.startswith("-A") and "-j ACCEPT" in line and "--ctdir REPLY" not in line:
                    self.assertIn("/32", line)
                    self.assertIn("--dport", line)
            self.assertEqual(policy.count("-j REJECT"), 2)

    def test_ipv6_is_explicitly_denied_and_network_name_matches_compose(self):
        policy = self.read("security/local/rules.v6")
        self.assertEqual(policy.count("-j REJECT"), 2)
        self.assertNotIn("-j ACCEPT", policy)
        self.assertIn("NETWORK=ssh-wan-fixture-a1b2c3d4-local", self.read("security/local/node.vars"))

    def test_cloud_only_receives_public_keys_and_exact_receiver_allowlists(self):
        root = self.output / "security/cloud"
        self.assertTrue(any((root / "public-keys").iterdir()))
        self.assertFalse(any(path.name == "keys" for path in root.rglob("*")))
        policy = self.read("security/cloud/sshd.conf")
        for restriction in ("MaxSessions 0", "PermitTTY no", "AllowAgentForwarding no", "X11Forwarding no", "PermitTunnel no", "AllowStreamLocalForwarding no"):
            self.assertIn(restriction, policy)
        for line in policy.splitlines():
            if line.strip().startswith(("PermitOpen ", "PermitListen ")):
                self.assertNotIn("*", line)
                self.assertNotIn("0.0.0.0", line)
                self.assertNotIn(" any", line)
        for name in ("local-cloud-data", "remote-cloud-data"):
            line = next(line for line in self.read("security/cloud/authorized-key-options.tsv").splitlines() if line.startswith(name + "\t"))
            self.assertEqual(line.count("permitopen="), 1)
            self.assertEqual(line.count("permitlisten="), 1)
            self.assertNotIn(":22\"", line)

    def test_gateway_forwards_are_fixed_and_local_boundary_does_not_depend_on_cloud_config(self):
        gateway = self.read("gateways/local/tunnels/local-cloud-data.vars")
        self.assertIn("SSH_PORT=22", gateway)
        self.assertNotIn("-D ", gateway)
        self.assertNotIn("0.0.0.0", gateway)
        targets = self.read("gateways/local/tunnels/local-cloud-data.targets")
        self.assertIn("192.0.2.11 54331", targets)
        self.assertNotIn("198.51.100.20", targets)
        firewall = self.read("gateways/local/gateway-firewall.sh")
        self.assertIn("meta skuid", firewall)
        self.assertIn("ct direction reply", firewall)
        self.assertIn("reject with icmpx", firewall)
        self.assertNotIn("flush ruleset", firewall)
        self.assertIn("--check", self.read("gateways/local/procd-ssh"))
        self.assertIn("pgw-a1b2c3d4-1-ssh stop", self.read("gateways/local/procd-fw"))

    def test_home_receiver_bundle_does_not_copy_database_or_other_gateway_secrets(self):
        receiver = self.output / "gateways/remote/ssh-server"
        self.assertTrue((receiver / "ssh-server-install.sh").is_file())
        self.assertTrue((receiver / "public-keys/local-remote-data.pub").is_file())
        self.assertFalse(any(path.name == "keys" for path in receiver.rglob("*")))

    def test_existing_unowned_policy_and_changed_public_key_are_rejected(self):
        target = self.output / "security/local/node.vars"
        target.write_text("# unrelated administrator file\n")
        with self.assertRaisesRegex(ValueError, "unowned"):
            render_security(self.plan, self.output)
        target.unlink()
        render_security(self.plan, self.output)
        target = self.output / "security/cloud/public-keys/local-cloud-data.pub"
        target.write_text("unexpected authorization\n")
        with self.assertRaisesRegex(ValueError, "differs"):
            render_security(self.plan, self.output)

    def test_unsafe_forward_destinations_and_tunnel_names_are_rejected(self):
        for field, value in (("target_ip", "0.0.0.0"), ("target_port", 22), ("direction", "D")):
            plan = copy.deepcopy(self.plan)
            plan["tunnels"][0]["forwards"][0][field] = value
            with self.assertRaises(ValueError):
                render_security(plan, self.output)
        plan = copy.deepcopy(self.plan)
        plan["tunnels"][0]["name"] = "../unsafe"
        with self.assertRaises(ValueError):
            render_security(plan, self.output)

    def test_receiver_validates_candidate_before_replacing_installed_policy(self):
        script = self.read("security/cloud/ssh-server-install.sh")
        self.assertLess(script.index('verify_effective "$work/config"', script.index("render_authorized\n# Validate")), script.index('server_changed=true'))
        self.assertIn("restore_server_files", script)
        self.assertIn("Existing SSH policy overrides the exact forwarding allowlist", script)

    def test_direct_gateway_install_guards_ancestors_before_sourcing_and_opens_only_project_namespace(self):
        script = self.read("gateways/local/gateway-install.sh")
        self.assertLess(script.index('protected_directory "$parent"'), script.index('. "$ROOT/gateway.vars"'))
        self.assertIn('[ "$parent" != / ] || break', script)
        self.assertIn("& 0022", script)
        self.assertIn('[ "$parent" = /opt ] || chmod a+x "$parent"', script)
        self.assertIn('case "$INSTALL_ROOT" in "/opt/one-postgres-ha-wan/$INSTANCE/gateway-$NODE")', script)
        self.assertIn("INSTALL_ROOT=/opt/one-postgres-ha-wan/a1b2c3d4e5f60718/gateway-local", self.read("gateways/local/gateway.vars"))
        self.assertIn("ROOT='/opt/one-postgres-ha-wan/a1b2c3d4e5f60718/gateway-local'", self.read("gateways/local/procd-fw"))

    def test_linux_and_busybox_account_comments_are_valid_passwd_fields(self):
        for script_path, node in (("gateways/local/gateway-install.sh", "local"), ("security/cloud/ssh-server-install.sh", "cloud"), ("gateways/remote/ssh-server/ssh-server-install.sh", "remote")):
            script = self.read(script_path)
            self.assertIn('ACCOUNT_MARKER="pgha-wan-$INSTANCE-$NODE"', script)
            self.assertIn('-g "$ACCOUNT_MARKER"', script)
            self.assertNotIn('--comment "$MARKER"', script)
            self.assertNotIn('-g "$MARKER"', script)
            if "ssh-server-install" in script_path:
                self.assertIn('--comment "$ACCOUNT_MARKER"', script)
                self.assertIn('[ "$account_marker" = "$ACCOUNT_MARKER" ]', script)
            marker = f"pgha-wan-{self.plan['instance_id']}-{node}"
            fields = f"pgwa1b2c3d4:x:65320:65320:{marker}:/var/empty:/bin/false".split(":")
            self.assertEqual(len(fields), 7)
            self.assertEqual(fields[4], marker)

    def test_publickey_unlock_happens_after_restricted_configuration_and_does_not_reset_ready_accounts(self):
        script = self.read("security/cloud/ssh-server-install.sh")
        self.assertLess(script.rindex("install_main_config\nserver_committed=true"), script.rindex("ensure_publickey_account\n"))
        self.assertIn('for tool in openssl chpasswd;', script)
        self.assertIn('chpasswd -e <"$work/account-shadow"', script)
        self.assertNotIn('chpasswd -e "$account_hash"', script)
        shell = str(Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "Git/bin/bash.exe") if os.name == "nt" else shutil.which("bash")
        if not shell or not Path(shell).is_file():
            self.skipTest("Bash is required for isolated account-state checks")
        work = self.directory / "account-test"
        (work / "bin").mkdir(parents=True)
        (work / "shadow").write_text("fixture:!:0:0:99999:7:::\n")
        fake_tools = {
            "openssl": '#!/bin/sh\nprintf "openssl %s\\n" "$*" >>"$work/calls"\ncase "$1" in rand) printf "random-fixture-entropy\\n" ;; passwd) cat >/dev/null; printf \'$6$fixture$unpredictable-test-value\\n\' ;; *) exit 1 ;; esac\n',
            "chpasswd": '#!/bin/sh\nprintf "chpasswd %s\\n" "$*" >>"$work/calls"\nIFS=: read -r user hash\n[ "$user" = fixture ] || exit 1\nprintf "%s:%s:0:0:99999:7:::\\n" "$user" "$hash" >"$work/shadow"\n',
        }
        for name, content in fake_tools.items():
            path = work / "bin" / name
            path.write_text(content, encoding="utf-8", newline="\n")
            path.chmod(0o700)
        helpers = "\n".join(re.search(r"(?ms)^" + name + r"\(\) \{.*?^\}", script).group() for name in ("account_needs_unlock", "ensure_publickey_account"))
        helpers = helpers.replace("/etc/shadow", '"$work/shadow"')
        harness = work / "run.sh"
        harness.write_text('set -eu\ncd "$1"\nexport work="$PWD"\nexport PATH="$work/bin:$PATH"\nSSH_USER=fixture\nfail() { printf "%s\\n" "$1" >&2; exit 1; }\nverify_account() { :; }\n' + helpers + '\nensure_publickey_account\ncp "$work/shadow" "$work/first"\nensure_publickey_account\ncmp "$work/first" "$work/shadow"\n', encoding="utf-8", newline="\n")
        result = subprocess.run([shell, str(harness), str(work)], text=True, capture_output=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((work / "calls").read_text().splitlines(), ["openssl rand -hex 32", "openssl passwd -6 -stdin", "chpasswd -e"])
        self.assertNotIn("fixture:", result.stdout + result.stderr)
        self.assertFalse((work / "account-random").exists())
        self.assertFalse((work / "account-hash").exists())
        self.assertFalse((work / "account-shadow").exists())

    def test_busybox_creation_rejects_unknown_groups_and_rolls_back_only_new_unused_groups(self):
        for path in ("gateways/local/gateway-install.sh", "security/cloud/ssh-server-install.sh"):
            script = self.read(path)
            self.assertIn("An unrelated group already uses the dedicated name or GID", script)
            self.assertIn('if ! adduser -D -H', script)
            self.assertIn('$1==name && $3==gid && $4==""', script)
            self.assertIn("'$4==gid {found=1} END {exit !found}' /etc/passwd", script)
            self.assertIn("only its newly-created unused group was eligible for removal", script)

    def test_actual_runtime_previews_do_not_call_network_or_modify_files(self):
        shell = str(Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "Git/bin/bash.exe") if os.name == "nt" else shutil.which("bash")
        if not shell or not Path(shell).is_file():
            self.skipTest("Bash is required for non-mutating runtime previews")
        before = {str(path.relative_to(self.output)): path.read_bytes() for path in self.output.rglob("*") if path.is_file()}
        for script in ("security/local/node-firewall.sh", "gateways/local/gateway-firewall.sh", "gateways/local/gateway-install.sh", "security/cloud/ssh-server-install.sh"):
            with self.subTest(script=script):
                result = subprocess.run([shell, str(self.output / script), "--plan"], text=True, encoding="utf-8", capture_output=True, timeout=20)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertFalse(json.loads(result.stdout)["modified"])
        after = {str(path.relative_to(self.output)): path.read_bytes() for path in self.output.rglob("*") if path.is_file()}
        self.assertEqual(before, after)


if __name__ == "__main__":
    unittest.main()
