#!/usr/bin/env python3
"""Real generated SSH receiver installer, only inside owned disposable containers.

Requires an empty Linux Docker validation VM and cached images. No host SSH,
OpenWrt procd, application, database or firewall acceptance is claimed here.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import secrets
import shlex
import shutil
import signal
import subprocess
import sys
import textwrap
import time

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
from ssh_wan.model import normalize_config
from ssh_wan.security import render_security
from fixture import raw_config

LABEL = "io.one-postgres-ha.ssh-wan-receiver-test"
BUSYBOX_IMAGE = "haproxy:3.2.25-alpine@sha256:5d97434a423c2533cfeb42874d45cf6d69a840b60334582dfbfd5008e94c80be"


class ReceiverTest:
    def __init__(self, gateway_image: str, busybox_image: str):
        self.identity = secrets.token_hex(8)
        self.prefix = "pgw-receiver-" + self.identity[:8]
        self.work = ROOT / ".local/integration" / self.prefix
        if self.work.exists() or any(path.is_symlink() for path in (self.work, *self.work.parents)):
            raise RuntimeError("Unsafe or existing private test directory")
        self.work.mkdir(parents=True, mode=0o700)
        self.gateway_image, self.busybox_image = gateway_image, busybox_image
        self.containers: list[str] = []
        self.network = self.prefix + "-internal"
        self.network_created = False
        self.events: list[str] = []
        self.ownership: dict[str, dict] = {}
        self.server, self.client = self.prefix + "-server", self.prefix + "-client"
        self.user = "pgw" + self.identity[:8]
        self.baseline: dict = {}

    def run(self, args: list[str], *, check: bool = True, data: str | None = None, timeout: int = 90):
        result = subprocess.run(args, input=data, capture_output=True, text=True, timeout=timeout)
        if check and result.returncode:
            raise RuntimeError(f"{args[0]} failed ({result.returncode}): {(result.stdout + result.stderr)[-5000:]}")
        return result

    def docker(self, *args: str, **kwargs):
        return self.run(["docker", *args], **kwargs)

    def execute(self, name: str, *args: str, **kwargs):
        return self.docker("exec", "-i", name, *args, **kwargs)

    def note(self, message: str):
        self.events.append(message)
        print("PASS: " + message, flush=True)

    def record_container(self, name: str, info: dict | None = None):
        info = info or json.loads(self.docker("inspect", name).stdout)[0]
        labels = info["Config"].get("Labels") or {}
        if labels.get(LABEL) != self.identity:
            raise RuntimeError("Refusing to record an unowned validation container")
        volumes = []
        for mount in info.get("Mounts", []):
            if mount.get("Type") != "volume":
                continue
            inspected = self.docker("volume", "inspect", mount["Name"], check=False)
            metadata = json.loads(inspected.stdout)[0] if inspected.returncode == 0 else {}
            volumes.append({"name": mount["Name"], "destination": mount["Destination"],
                            "engine_labels": metadata.get("Labels"), "driver": metadata.get("Driver"),
                            "owner_container_id": info["Id"], "owner_run": self.identity})
        self.ownership[name] = {"id": info["Id"], "label": self.identity, "volumes": volumes}
        path = self.work / "cleanup-ownership.json"
        temporary = path.with_suffix(".new")
        descriptor = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump({"run": self.identity, "containers": self.ownership,
                       "volume_removal": "docker rm --volumes only; Docker decides anonymous volumes; no direct volume deletion"}, stream, indent=2)
            stream.write("\n")
        os.replace(temporary, path)

    def preflight(self):
        if sys.platform != "linux" or os.geteuid() != 0:
            raise RuntimeError("Run only as root on a disposable Linux validation VM")
        if os.environ.get("DOCKER_HOST") or os.environ.get("DOCKER_CONTEXT"):
            raise RuntimeError("Use the validation VM's default local Docker context")
        endpoint = self.docker("context", "inspect", "--format", '{{.Endpoints.docker.Host}}').stdout.strip()
        if endpoint != "unix:///var/run/docker.sock":
            raise RuntimeError("Only the local validation VM Docker socket is allowed")
        if "docker desktop" in self.docker("info", "--format", "{{.OperatingSystem}}").stdout.lower():
            raise RuntimeError("Docker Desktop is excluded")
        if self.docker("ps", "-aq").stdout.strip():
            raise RuntimeError("The validation VM must have no existing containers")
        for command in ("ssh-keygen",):
            if not shutil.which(command):
                raise RuntimeError(f"Missing controller tool: {command}")
        for image in (self.gateway_image, self.busybox_image):
            self.docker("image", "inspect", image)
        self.baseline = {
            "networks": self.docker("network", "ls", "-q").stdout.splitlines(),
            "images": self.docker("image", "ls", "-q", "--no-trunc").stdout.splitlines(),
            "volumes": self.docker("volume", "ls", "-q").stdout.splitlines(),
        }

    def key(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(path)])
        path.chmod(0o400)

    def inputs(self):
        raw = raw_config(self.work)
        raw["instance_id"] = self.identity
        plan = normalize_config(raw, self.work)
        bundle = self.work / "bundle"
        for tunnel in plan["tunnels"]:
            origin = plan["nodes"][tunnel["home_node"] - 1]["name"]
            self.key(bundle / "gateways" / origin / "keys" / tunnel["name"])
        render_security(plan, bundle)
        self.policy = bundle / "security/cloud"
        # The server mount contains its own host identity plus the cloud public role only.
        server = self.work / "server"
        server.mkdir(mode=0o700)
        self.key(server / "host_key")
        baseline = ("Port 2222\nListenAddress 0.0.0.0\nHostKey /server/host_key\n"
                    "PidFile /run/pgha-test-sshd.pid\nUsePAM no\nPasswordAuthentication no\n"
                    "KbdInteractiveAuthentication no\nPermitRootLogin no\n"
                    "AuthorizedKeysFile /etc/ssh/unrelated_authorized_keys\nLogLevel VERBOSE\n")
        (server / "baseline").write_text(baseline)
        (server / "start.sh").write_text(textwrap.dedent("""\
            #!/bin/sh
            set -eu
            mkdir -p /run/sshd /etc/init.d /server-bin
            cp /server/baseline /etc/ssh/sshd_config
            cp /server/unrelated_authorized_keys /etc/ssh/unrelated_authorized_keys
            cp /etc/ssh/unrelated_authorized_keys /run/unrelated-before
            # This container has no systemd; the installer uses its real OpenWrt-style reload branch.
            printf '#!/bin/sh\\nexit 1\\n' >/server-bin/systemctl
            printf '#!/bin/sh\\n[ "$1" = reload ] || exit 1\\nkill -HUP "$(cat /run/pgha-test-sshd.pid)"\\n' >/etc/init.d/sshd
            chmod 755 /etc/init.d/sshd /server-bin/systemctl
            /usr/sbin/sshd -t
            /usr/sbin/sshd
            exec sleep infinity
            """))
        client = self.work / "client"
        client.mkdir(mode=0o700)
        shutil.copyfile(bundle / "gateways/local/keys/local-cloud-data", client / "correct")
        (client / "correct").chmod(0o400)
        self.key(client / "wrong")
        # This unrelated global authorization must neither authorize the dedicated user nor be removed.
        shutil.copyfile(client / "wrong.pub", server / "unrelated_authorized_keys")
        host_public = (server / "host_key.pub").read_text().split()
        (client / "known_hosts").write_text("[receiver]:2222 " + " ".join(host_public[:2]) + "\n")
        self.busybox_script(bundle)

    def start(self):
        self.docker("network", "create", "--internal", "--label", f"{LABEL}={self.identity}", self.network)
        self.network_created = True
        for name, mounts, command in (
            (self.server, [(self.work / "server", "/server"), (self.policy, "/policy")], ["sh", "/server/start.sh"]),
            (self.client, [(self.work / "client", "/client")], ["sleep", "infinity"]),
        ):
            arguments = ["run", "-d", "--init", "--name", name, "--label", f"{LABEL}={self.identity}",
                         "--network", self.network, "--user", "0", "--security-opt", "no-new-privileges:true"]
            if name == self.server:
                arguments += ["--network-alias", "receiver"]
            for source, target in mounts:
                arguments += ["--mount", f"type=bind,src={source},dst={target},readonly"]
            self.containers.append(name)
            self.docker(*arguments, "--entrypoint", "/bin/sh", self.gateway_image, "-c", shlex.join(command))
            self.record_container(name)
        for _ in range(30):
            if self.execute(self.server, "test", "-s", "/run/pgha-test-sshd.pid", check=False).returncode == 0:
                break
            time.sleep(0.2)
        else:
            raise RuntimeError("Isolated receiver did not start")

    def installer(self, mode: str):
        return self.execute(self.server, "env", "PATH=/server-bin:/usr/sbin:/usr/bin:/sbin:/bin", "sh", "/policy/ssh-server-install.sh", mode)

    def ssh(self, key: str, *, shell: bool = False):
        args = ["timeout", "5", "ssh", "-v", "-F", "/dev/null", "-p", "2222", "-i", "/client/" + key,
                "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes", "-o", "StrictHostKeyChecking=yes",
                "-o", "UserKnownHostsFile=/client/known_hosts", "-o", "GlobalKnownHostsFile=/dev/null",
                "-o", "ConnectTimeout=3", "-o", "ForwardAgent=no", "-o", "ForwardX11=no"]
        args += ["-nT" if shell else "-NT", self.user + "@receiver"]
        if shell:
            args += ["id"]
        return self.execute(self.client, *args, check=False, timeout=15)

    def receiver_checks(self):
        before = self.execute(self.server, "sha256sum", "/etc/ssh/sshd_config").stdout
        self.installer("--plan")
        if self.execute(self.server, "sha256sum", "/etc/ssh/sshd_config").stdout != before:
            raise RuntimeError("Installer preview changed the SSH configuration")
        self.installer("--apply")
        self.installer("--check")
        self.execute(self.server, "sh", "-c", 'awk -F: -v u="$1" \'$1==u {print $2}\' /etc/shadow >/run/account-hash-before; chmod 600 /run/account-hash-before', "sh", self.user)
        self.installer("--apply")
        self.installer("--check")
        self.execute(self.server, "sh", "-c", 'awk -F: -v u="$1" \'$1==u {print $2}\' /etc/shadow >/run/account-hash-after; cmp /run/account-hash-before /run/account-hash-after', "sh", self.user)
        self.note("generated receiver plan/apply/check/repeated-apply; successful account hash preserved")
        success = self.ssh("correct")
        authenticated = 'using "publickey"' in success.stderr or "Authentication succeeded (publickey)" in success.stderr
        if success.returncode != 124 or not authenticated:
            raise RuntimeError("Correct key did not establish an authenticated forwarding-only connection: " + success.stderr[-3000:])
        denied = self.ssh("correct", shell=True)
        session_refused = any(message in denied.stderr.lower() for message in ("channel 0: open failed:", "session open refused", "session request failed"))
        if not denied.returncode or denied.stdout or not session_refused or 'using "publickey"' not in denied.stderr:
            raise RuntimeError("Authenticated interactive/exec session was not explicitly denied: " + denied.stderr[-3000:])
        wrong = self.ssh("wrong")
        if wrong.returncode != 255 or "Permission denied" not in wrong.stderr or 'using "publickey"' in wrong.stderr:
            raise RuntimeError("Wrong key was not rejected during authentication")
        self.note("UsePAM=no accepts correct public key; MaxSessions=0 rejects exec; unrelated key rejected")
        self.installer("--remove")
        self.execute(self.server, "cmp", "/server/baseline", "/etc/ssh/sshd_config")
        self.execute(self.server, "cmp", "/run/unrelated-before", "/etc/ssh/unrelated_authorized_keys")
        if self.execute(self.server, "id", self.user, check=False).returncode == 0:
            raise RuntimeError("Dedicated account survived removal")
        self.installer("--remove")
        self.note("receiver removal restored baseline SSH bytes, removed own account and retained unrelated authorization")

    def busybox_script(self, bundle: Path):
        script = ["#!/bin/sh", "set -eu", 'fail() { printf "%s\\n" "$1" >&2; exit 1; }',
                  "addgroup -g 65320 pgwgecos",
                  f"adduser -D -H -s /bin/false -h /var/empty -g pgha-wan-{self.identity}-fixture -G pgwgecos -u 65320 pgwgecos",
                  f"awk -F: '$1==\"pgwgecos\" && $3==65320 && $4==65320 && $5==\"pgha-wan-{self.identity}-fixture\" {{found=1}} END {{exit !found}}' /etc/passwd",
                  "deluser pgwgecos", "if grep -q '^pgwgecos:' /etc/group; then delgroup pgwgecos; fi"]
        for index, (path, variable) in enumerate(((bundle / "gateways/local/gateway-install.sh", "LOCAL_USER"), (self.policy / "ssh-server-install.sh", "SSH_USER")), 1):
            source = path.read_text()
            start = source.index(f'  if awk -F: -v name="${variable}"')
            end = source.index("\n  fi", source.index("  if ! adduser", start)) + len("\n  fi")
            branch = textwrap.dedent(source[start:end])
            # A real unsupported adduser option injects failure; the generated rollback remains unchanged.
            branch = branch.replace("if ! adduser -D -H", "if ! adduser --pgha-test-intentional-failure -D -H", 1)
            script += ["if (", f"{variable}=pgwretry{index}", f"LOCAL_UID={65320 + index}", f"ACCOUNT_MARKER=pgha-wan-{self.identity}-retry{index}", branch,
                       "); then fail 'Injected adduser failure unexpectedly succeeded'; fi",
                       f"if grep -q '^pgwretry{index}:' /etc/group; then fail 'New unused group survived failed account creation'; fi"]
        script += ["printf 'BUSYBOX_ACCOUNT_AND_RETRY_OK\\n'"]
        (self.work / "busybox.sh").write_text("\n".join(script) + "\n")

    def busybox_checks(self):
        name = self.prefix + "-busybox"
        self.containers.append(name)
        result = self.docker("run", "--init", "--name", name, "--label", f"{LABEL}={self.identity}",
                             "--network", "none", "--user", "0", "--entrypoint", "/bin/sh",
                             "--mount", f"type=bind,src={self.work / 'busybox.sh'},dst=/test.sh,readonly",
                             self.busybox_image, "/test.sh")
        self.record_container(name)
        if "BUSYBOX_ACCOUNT_AND_RETRY_OK" not in result.stdout:
            raise RuntimeError("BusyBox account validation did not finish")
        self.note("real Alpine BusyBox accepts dedicated GECOS/UID; both generated failure branches remove only their new unused groups")

    def cleanup(self):
        errors = []
        for name in reversed(self.containers):
            exists = self.docker("inspect", name, check=False)
            if exists.returncode:
                continue
            info = json.loads(exists.stdout)[0]
            owner = (info["Config"].get("Labels") or {}).get(LABEL)
            if owner != self.identity:
                errors.append("Container ownership changed: " + name)
                continue
            try:
                self.record_container(name, info)
            except Exception as failure:
                errors.append("Cannot record owned container mounts: " + str(failure))
            if self.docker("rm", "-f", "-v", name, check=False).returncode:
                errors.append("Cannot remove owned container: " + name)
        if self.network_created:
            info = self.docker("network", "inspect", self.network, check=False)
            if info.returncode == 0:
                if json.loads(info.stdout)[0]["Labels"].get(LABEL) != self.identity:
                    errors.append("Network ownership changed")
                else:
                    if self.docker("network", "rm", self.network, check=False).returncode:
                        errors.append("Cannot remove owned internal network")
        # These are only this run's generated bind inputs, never inventories or site credentials.
        for relative in ("bundle", "server", "client"):
            path = self.work / relative
            if path.exists():
                if path.is_symlink() or path.resolve().parent != self.work.resolve() or any(item.is_symlink() for item in path.rglob("*")):
                    errors.append("Unsafe generated-secret path; inspect: " + str(path))
                else:
                    shutil.rmtree(path)
        if self.baseline:
            for kind, args in (("networks", ("network", "ls", "-q")), ("images", ("image", "ls", "-q", "--no-trunc")), ("volumes", ("volume", "ls", "-q"))):
                if sorted(self.docker(*args).stdout.splitlines()) != sorted(self.baseline[kind]):
                    errors.append("Docker " + kind + " baseline changed")
            if self.docker("ps", "-aq").stdout.strip():
                errors.append("A validation container remains")
        if errors:
            raise RuntimeError("; ".join(errors))
        self.note("owned containers, internal network and all test private keys removed; Docker images retained")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--disposable-vm", required=True, action="store_true")
    parser.add_argument("--gateway-image", default=os.environ.get("HA_WAN_GATEWAY_IMAGE", "one-postgres-ha-ssh-lab:1"))
    parser.add_argument("--busybox-image", default=BUSYBOX_IMAGE)
    args = parser.parse_args()
    def interrupted(number, _frame):
        raise InterruptedError(f"Signal {number}; removing only owned validation resources")
    signal.signal(signal.SIGTERM, interrupted)
    signal.signal(signal.SIGINT, interrupted)
    lab = ReceiverTest(args.gateway_image, args.busybox_image)
    error = None
    try:
        lab.preflight()
        lab.inputs()
        lab.start()
        lab.receiver_checks()
        lab.busybox_checks()
    except Exception as failure:
        error = type(failure).__name__ + ": " + str(failure)
        print("FAIL: " + error, file=sys.stderr, flush=True)
    finally:
        try:
            lab.cleanup()
        except Exception as failure:
            error = (error + "; " if error else "") + "cleanup: " + str(failure)
            print("FAIL: cleanup: " + str(failure), file=sys.stderr, flush=True)
    result = {"status": "failed" if error else "passed", "error": error, "tests": lab.events,
              "scope": "real generated receiver installer in disposable Linux containers; real Alpine BusyBox account tools",
              "not_tested": "OpenWrt procd, physical hosts, production SSH or application/database HA"}
    (lab.work / "result.json").write_text(json.dumps(result, indent=2) + "\n")
    print("Evidence: " + str(lab.work), flush=True)
    return 1 if error else 0


if __name__ == "__main__":
    raise SystemExit(main())
