"""Portable local installer for a single allowlisted export, not a controller bundle."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys

LOCK_ROOT = Path("/run/lock")


def require(ok: bool, message: str) -> None:
    if not ok:
        raise ValueError(message)


def regular(path: Path) -> None:
    require(not any(parent.is_symlink() for parent in (path, *path.parents)) and path.is_file(),
            "Unsafe or missing exported file")


def read_export(bundle: Path) -> dict:
    regular(bundle / "export.json")
    metadata = json.loads((bundle / "export.json").read_text(encoding="utf-8"))
    require(metadata.get("schema_version") == 1 and metadata.get("kind") in ("node", "gateway"), "Invalid export metadata")
    require(isinstance(metadata.get("instance_id"), str) and re.fullmatch(r"[a-f0-9]{16}", metadata["instance_id"]) is not None,
            "Invalid instance identity")
    require(isinstance(metadata.get("name"), str) and re.fullmatch(r"[a-z][a-z0-9-]{0,30}", metadata["name"]) is not None,
            "Invalid exported node name")
    expected = f"/opt/one-postgres-ha-wan/{metadata['instance_id']}/{metadata['kind']}-{metadata['name']}"
    require(metadata.get("destination") == expected, "Unexpected deployment destination")
    files = metadata.get("files")
    require(isinstance(files, dict) and 1 <= len(files) <= 500, "Incomplete export manifest")
    for relative, digest in files.items():
        path = Path(relative)
        require(not path.is_absolute() and ".." not in path.parts and "\\" not in relative,
                "Unsafe export member")
        require(re.fullmatch(r"[a-f0-9]{64}", digest) is not None, "Invalid export digest")
        regular(bundle / path)
        require(hashlib.sha256((bundle / path).read_bytes()).hexdigest() == digest, "Export changed after generation")
    if bundle == Path(expected):
        regular(bundle / ".deployment.json")
        receipt = json.loads((bundle / ".deployment.json").read_text(encoding="utf-8"))
        require(all(receipt.get(key) == metadata.get(key) for key in
                    ("instance_id", "name", "kind", "configuration_sha256")), "Installed identity differs from export")
    else:
        actual = {str(path.relative_to(bundle)).replace(os.sep, "/") for path in bundle.rglob("*") if path.is_file()}
        require(actual == set(files) | {"export.json"}, "Unknown files in export; refusing to copy them")
    return metadata


def run(arguments: list[str], capture: bool = False) -> str:
    result = subprocess.run(arguments, text=True, check=True, capture_output=capture)
    return result.stdout if capture else ""


def docker(metadata: dict, target: Path, *arguments: str, capture: bool = False) -> str:
    return run(["docker", "compose", "--project-directory", str(target), "-f", str(target / "docker-compose.yml"), *arguments], capture)


def write_lifecycle(output: Path, metadata: dict) -> None:
    (output / ".operate.py").write_text(Path(__file__).read_text(encoding="utf-8"), encoding="utf-8", newline="\n")
    for action in ("install", "uninstall", "status"):
        script = output / f"{action}.sh"
        script.write_text("#!/bin/sh\nset -eu\numask 077\nROOT=$(CDPATH= cd -- \"$(dirname -- \"$0\")\" && pwd -P)\n"
                          + f'exec python3 "$ROOT/.operate.py" {action} --bundle "$ROOT" "$@"\n', encoding="utf-8", newline="\n")
        script.chmod(0o700)


def destination(metadata: dict) -> Path:
    target = Path(metadata["destination"])
    require(not any(parent.is_symlink() for parent in (target, *target.parents)), "Deployment path contains a symlink")
    marker = target / ".deployment.json"
    if target.exists():
        require(marker.is_file() and not marker.is_symlink(), "Unknown nonempty deployment directory")
        old = json.loads(marker.read_text(encoding="utf-8"))
        for key in ("instance_id", "name", "kind", "configuration_sha256"):
            require(old.get(key) == metadata.get(key), "Installed identity/configuration changed; data was preserved")
        regular(target / "export.json")
        installed = json.loads((target / "export.json").read_text(encoding="utf-8"))
        def identities(files: dict) -> dict:
            return {path: digest for path, digest in files.items() if path.startswith(("secrets/", "keys/"))
                    or "/public-keys/" in path or Path(path).name in ("known_hosts", ".instance.json")}
        require(identities(installed["files"]) == identities(metadata["files"]),
                "Credentials differ from the installed instance; refusing an implicit identity rotation")
    return target


def ownership_files(target: Path) -> None:
    owners = json.loads((target / "file-owners.json").read_text())
    for relative, owner in owners.items():
        path = target / relative
        require(".." not in Path(relative).parts and not Path(relative).is_absolute(), "Unsafe ownership path")
        require(not path.is_symlink(), "Ownership target is a symlink")
        if relative.startswith("data/"):
            if not path.exists():
                path.mkdir(parents=True, mode=0o700)
            require(path.is_dir(), "Invalid data directory")
        else:
            regular(path)
        # Never recursively chown an unknown tree. PG/etcd create their own files.
        os.chown(path, int(owner["uid"]), int(owner["gid"]))
        os.chmod(path, int(owner["mode"], 8))


def ensure_network(target: Path) -> None:
    spec = json.loads((target / "network-spec.json").read_text())
    existing = subprocess.run(["docker", "network", "inspect", spec["name"]], capture_output=True, text=True)
    if existing.returncode == 0:
        item = json.loads(existing.stdout)[0]
        require(all(item.get("Labels", {}).get(key) == value for key, value in spec["labels"].items()), "Network belongs to another instance")
        require(item.get("Driver") == "bridge" and all(item.get("Options", {}).get(key) == value for key, value in spec["driver_opts"].items()),
                "Existing bridge options differ")
        addresses = [{"subnet": entry.get("Subnet"), "gateway": entry.get("Gateway")}
                     for entry in item.get("IPAM", {}).get("Config", [])]
        require(addresses == spec["ipam"]["config"] and item.get("EnableIPv6") is False, "Existing bridge address changed")
        return
    require(subprocess.run(["docker", "info"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0,
            "Cannot inspect Docker; not assuming the network is absent")
    # Refuse overlapping local routes and Docker networks, rather than displacing them.
    all_ids = run(["docker", "network", "ls", "-q"], True).split()
    import ipaddress
    intended = ipaddress.ip_network(spec["ipam"]["config"][0]["subnet"])
    if all_ids:
        for network in json.loads(run(["docker", "network", "inspect", *all_ids], True)):
            for entry in network.get("IPAM", {}).get("Config") or []:
                subnet = entry.get("Subnet")
                if subnet and ":" not in subnet:
                    require(not intended.overlaps(ipaddress.ip_network(subnet)), "Docker subnet overlaps an existing network")
    for route in json.loads(run(["ip", "-j", "-4", "route", "show", "table", "all"], True)):
        subnet = route.get("dst", "default")
        if subnet != "default":
            require(not intended.overlaps(ipaddress.ip_network(subnet, strict=False)), "Docker subnet overlaps a host route")
    arguments = ["docker", "network", "create", "--driver", "bridge"]
    for key, value in spec["driver_opts"].items():
        arguments += ["--opt", f"{key}={value}"]
    for key, value in spec["labels"].items():
        arguments += ["--label", f"{key}={value}"]
    entry = spec["ipam"]["config"][0]
    arguments += ["--subnet", entry["subnet"], "--gateway", entry["gateway"], spec["name"]]
    run(arguments)


def systemd_unit(metadata: dict, target: Path) -> Path:
    return Path("/etc/systemd/system") / f"pgha-wan-{metadata['instance_id']}-{metadata['name']}.service"


def node_preflight(metadata: dict) -> None:
    require(Path("/run/systemd/system").is_dir(), "A systemd Linux node is required")
    for command in ("docker", "bash", "iptables", "ip6tables", "iptables-restore", "ip6tables-restore", "ip", "systemctl", "flock", "fuser"):
        require(shutil.which(command) is not None, f"Required node command is missing: {command}")
    expected = "x86_64" if metadata["node"]["architecture"] == "amd64" else "aarch64"
    require(os.uname().machine in (expected, "arm64" if expected == "aarch64" else expected), "Host architecture differs from the explicit node configuration")
    device = Path("/dev/watchdog")
    require(device.exists() and stat.S_ISCHR(device.stat().st_mode), "A separately verified watchdog is required; no automatic disable/bypass")
    users = subprocess.run(["fuser", "/dev/watchdog"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    require(users.returncode in (0, 1), "Cannot inspect watchdog ownership")
    if users.returncode == 0:
        # A retry may find this instance's Patroni; another cluster's watchdog must never be shared.
        target = Path(metadata["destination"])
        require((target / ".deployment.json").is_file(), "Watchdog is already in use; exclusive hardware validation is required")
        pids = run(["docker", "compose", "--project-directory", str(target), "-f", str(target / "docker-compose.yml"), "ps", "-q", "postgres"], True).split()
        require(len(pids) == 1, "Cannot identify the running instance's watchdog owner")
        root_pid = run(["docker", "inspect", "--format", "{{.State.Pid}}", pids[0]], True).strip()
        scope = Path(f"/proc/{root_pid}/cgroup").read_text()
        require(all(Path(f"/proc/{pid}/cgroup").read_text() == scope for pid in users.stdout.split()), "Watchdog belongs to another process")
    require(Path("/proc/sys/net/ipv4/ip_forward").read_text().strip() == "1", "Docker forwarding must already be prepared")
    run(["docker", "compose", "version"], True)


def stage_export(bundle: Path, target: Path, metadata: dict) -> None:
    for parent in (target.parent.parent, target.parent):
        if not parent.exists():
            parent.mkdir(mode=0o711)
        require(parent.is_dir() and not parent.is_symlink() and parent.stat().st_uid == 0,
                "Deployment namespace is not owned by root")
        require(parent.stat().st_mode & 0o022 == 0, "Deployment namespace is writable by another identity")
        # The tunnel UID needs traversal; individual node and key directories remain private.
        os.chmod(parent, stat.S_IMODE(parent.stat().st_mode) | 0o111)
    target.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(target, 0o700)
    for relative in metadata["files"]:
        source, dest = bundle / relative, target / relative
        require(not any(parent.is_symlink() for parent in (dest, *dest.parents)), "Installed path contains a symlink")
        dest.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if source != dest:
            shutil.copyfile(source, dest)
        os.chmod(dest, 0o600 if relative.startswith("secrets/") or "/keys/" in "/" + relative else 0o700 if relative.endswith(".sh") else 0o644)
    if bundle != target:
        shutil.copyfile(bundle / "export.json", target / "export.json")
    os.chmod(target / "export.json", 0o600)
    (target / ".deployment.json").write_text(json.dumps({key: metadata[key] for key in
        ("instance_id", "name", "kind", "configuration_sha256")}, indent=2) + "\n")
    os.chmod(target / ".deployment.json", 0o600)


def node_install(metadata: dict, target: Path) -> None:
    ownership_files(target)
    ensure_network(target)
    firewall = target / "security/node-firewall.sh"
    run(["bash", str(firewall), "--apply"])
    docker(metadata, target, "config", "--quiet")
    unit = systemd_unit(metadata, target)
    if unit.exists():
        require("# pgha-owner:" + metadata["instance_id"] in unit.read_text(), "Systemd unit is not owned by this instance")
    # on-failure containers do not auto-start on daemon reboot; this per-project gate starts them after filtering.
    unit.write_text(f"# pgha-owner:{metadata['instance_id']}\n[Unit]\nDescription=Isolated SSH-WAN PG {metadata['name']}\n"
                    "After=docker.service network-online.target\nRequires=docker.service\nPartOf=docker.service\nWants=network-online.target\n\n"
                    f"[Service]\nType=oneshot\nRemainAfterExit=yes\nWorkingDirectory={target}\n"
                    f"ExecStartPre=/bin/bash {firewall} --apply\n"
                    f"ExecStartPre=/bin/bash {firewall} --check\n"
                    f"ExecStart=/usr/bin/docker compose --project-directory {target} -f {target}/docker-compose.yml up -d\n"
                    f"ExecStop=/usr/bin/docker compose --project-directory {target} -f {target}/docker-compose.yml stop\n"
                    "TimeoutStartSec=300\nTimeoutStopSec=180\n\n[Install]\nWantedBy=multi-user.target\n")
    server = target / "security/ssh-server-install.sh"
    if server.exists():
        run(["sh", str(server), "--apply"])
    run(["systemctl", "daemon-reload"])
    run(["systemctl", "enable", unit.name])
    run(["systemctl", "restart", unit.name])


def remove_network(target: Path) -> None:
    spec = json.loads((target / "network-spec.json").read_text())
    inspected = subprocess.run(["docker", "network", "inspect", spec["name"]], capture_output=True, text=True)
    if inspected.returncode != 0:
        run(["docker", "info"], True)
        return
    network = json.loads(inspected.stdout)[0]
    require(all(network.get("Labels", {}).get(key) == value for key, value in spec["labels"].items()), "Refusing to remove an unowned network")
    require(not network.get("Containers"), "Network still has attached containers; they were preserved")
    run(["docker", "network", "rm", spec["name"]])


def check_attached_ownership(target: Path, metadata: dict) -> None:
    spec = json.loads((target / "network-spec.json").read_text())
    result = subprocess.run(["docker", "network", "inspect", spec["name"]], capture_output=True, text=True)
    if result.returncode != 0:
        run(["docker", "info"], True)
        return
    network = json.loads(result.stdout)[0]
    require(all(network.get("Labels", {}).get(key) == value for key, value in spec["labels"].items()),
            "Refusing an unowned network before stopping services")
    for container_id in network.get("Containers", {}):
        container = json.loads(run(["docker", "inspect", container_id], True))[0]
        labels = container.get("Config", {}).get("Labels", {})
        require(labels.get("io.one-postgres-ha.ssh-wan") == metadata["instance_id"] and
                labels.get("io.one-postgres-ha.node") == metadata["name"],
                "Unexpected network attachment; services and their boundary were preserved")


@contextmanager
def operation_lock(metadata: dict):
    import fcntl
    path = LOCK_ROOT / f"pgha-wan-{metadata['instance_id']}-{metadata['kind']}-{metadata['name']}.lock"
    descriptor = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        info = os.fstat(descriptor)
        require(stat.S_ISREG(info.st_mode) and info.st_uid == 0 and info.st_mode & 0o077 == 0,
                "Unsafe lifecycle lock")
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise ValueError("Another operation is active for this instance; nothing was changed") from error
        yield
    finally:
        os.close(descriptor)


def operate(bundle: Path, command: str, apply: bool = False, confirm: str | None = None, purge: bool = False) -> int:
    require(command in ("install", "uninstall", "status") and (not purge or command == "uninstall"), "Invalid lifecycle operation")
    if apply:
        metadata = read_export(bundle.absolute())
        destination(metadata)
        token = ("PURGE-" if purge else "UNINSTALL-" if command == "uninstall" else "INSTALL-") + metadata["instance_id"]
        require(confirm == token, "Explicit instance-specific confirmation is required")
        require(sys.platform.startswith("linux") and os.geteuid() == 0, "Apply must run as root on the selected Linux/OpenWrt host")
        with operation_lock(metadata):
            return _operate(bundle, command, apply, confirm, purge)
    return _operate(bundle, command, apply, confirm, purge)


def _operate(bundle: Path, command: str, apply: bool = False, confirm: str | None = None, purge: bool = False) -> int:
    bundle = bundle.absolute()
    metadata = read_export(bundle)
    target = destination(metadata)
    token = ("PURGE-" if purge else "UNINSTALL-" if command == "uninstall" else "INSTALL-") + metadata["instance_id"]
    if command != "status" and not apply:
        print(json.dumps({"status": "preview", "operation": command, "kind": metadata["kind"], "node": metadata["name"],
                          "destination": str(target), "data": "purge" if purge else "preserve", "host_modified": False,
                          "required_confirmation": token, "firewall_gate": "required_before_services"}, indent=2))
        return 0
    require(sys.platform.startswith("linux") and os.geteuid() == 0, "Apply/status must run as root on the selected Linux/OpenWrt host")
    if command == "status":
        require(target.is_dir(), "Instance is not installed on this host")
        if metadata["kind"] == "node":
            run(["bash", str(target / "security/node-firewall.sh"), "--check"])
            docker(metadata, target, "ps")
            print(json.dumps({"firewall": "verified", "sql_commit_verified": False,
                              "note": "Container/primary health does not prove synchronous commits can complete"}, indent=2))
        else:
            run(["sh", str(target / "gateway-install.sh"), "--check"])
        return 0
    require(confirm == token, "Explicit instance-specific confirmation is required")
    if command == "install":
        if metadata["kind"] == "node":
            node_preflight(metadata)
        stage_export(bundle, target, metadata)
        if metadata["kind"] == "node":
            node_install(metadata, target)
        else:
            run(["sh", str(target / "gateway-install.sh"), "--apply"])
    else:
        require(target.is_dir(), "Instance is not installed; no unknown paths were removed")
        if metadata["kind"] == "node":
            check_attached_ownership(target, metadata)
            unit = systemd_unit(metadata, target)
            if unit.exists():
                require("# pgha-owner:" + metadata["instance_id"] in unit.read_text(), "Foreign systemd unit was preserved")
                run(["systemctl", "disable", "--now", unit.name])
            docker(metadata, target, "down")
            server = target / "security/ssh-server-install.sh"
            if server.exists():
                run(["sh", str(server), "--remove"])
            run(["bash", str(target / "security/node-firewall.sh"), "--remove"])
            remove_network(target)
            if unit.exists():
                unit.unlink()
                run(["systemctl", "daemon-reload"])
        else:
            run(["sh", str(target / "gateway-install.sh"), "--remove"])
        if purge:
            mounts = json.loads(run(["findmnt", "--json", "--list", "--output", "TARGET"], True))
            require(not any(Path(item["target"]) == target or target in Path(item["target"]).parents
                            for item in mounts.get("filesystems", [])), "Nested mounts were preserved")
            require(shutil.rmtree.avoids_symlink_attacks, "This Python cannot safely remove a protected tree")
            shutil.rmtree(target)
    print(json.dumps({"status": command + "_completed", "instance_id": metadata["instance_id"], "data_purged": purge}, indent=2))
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=("install", "uninstall", "status"))
    parser.add_argument("--bundle", type=Path, required=True)
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--plan", action="store_true")
    action.add_argument("--apply", action="store_true")
    parser.add_argument("--confirm")
    parser.add_argument("--purge-data", action="store_true")
    args = parser.parse_args()
    try:
        raise SystemExit(operate(args.bundle, args.command, args.apply, args.confirm, args.purge_data))
    except (ValueError, OSError, subprocess.SubprocessError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        raise SystemExit(2) from None
