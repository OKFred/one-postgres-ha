#!/usr/bin/env python3
"""Explicit controller operations. Never remotely changes a host during rendering."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ssh_wan.model import ConfigError, load_config, require, name as valid_name, validate_plan

ROOT = Path(__file__).resolve().parents[2]
PRIVATE = ROOT / ".local" / "ssh-wan"


def private_path(path: Path) -> Path:
    path = path.absolute()
    require(".." not in path.parts, "Parent traversal is forbidden in private output paths")
    require((path != PRIVATE.parent and PRIVATE in path.parents) or path == PRIVATE,
            "Output must be under this project's .local/ssh-wan directory")
    current = path
    while current != ROOT:
        require(not current.is_symlink() and not (hasattr(current, "is_junction") and current.is_junction()),
                "Private output path contains a symlink or junction")
        require(current.parent != current, "Invalid private output path")
        current = current.parent
    return path


def write_json(path: Path, data: object) -> None:
    require(not path.is_symlink(), "Refusing a symlink output")
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = path.with_name(path.name + ".new")
    require(not temporary.exists() and not temporary.is_symlink(), "Unresolved temporary output exists")
    with temporary.open("x", encoding="utf-8", newline="\n") as stream:
        json.dump(data, stream, ensure_ascii=False, indent=2)
        stream.write("\n")
    temporary.chmod(0o600)
    temporary.replace(path)


def checked_known_hosts(plan: dict) -> None:
    for endpoint in plan["ssh"].values():
        source = Path(endpoint["known_hosts_file"])
        require(source.is_file() and not source.is_symlink() and 0 < source.stat().st_size <= 131072,
                "Missing verified known_hosts file; no automatic trust-on-first-use")
        text = source.read_text(encoding="utf-8")
        require("PRIVATE KEY" not in text and "\x00" not in text, "Expected public known_hosts data")
        # ssh-keygen understands hashed names and nonstandard ports without custom parsing.
        lookup = endpoint["host"] if endpoint["port"] == 22 else f"[{endpoint['host']}]:{endpoint['port']}"
        result = subprocess.run(["ssh-keygen", "-F", lookup, "-f", str(source)],
                                capture_output=True, text=True, check=False)
        require(result.returncode == 0, "The verified known_hosts file does not cover an SSH endpoint")


def tree_files(directory: Path) -> dict:
    files = {}
    for path in sorted(directory.rglob("*")):
        require(not path.is_symlink(), "Symlinks are not allowed in a generated bundle")
        require(path.is_file() or path.is_dir(), "Special files are not allowed in a generated bundle")
        if path.is_file() and path != directory / "bundle.json":
            files[path.relative_to(directory).as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
    return files


@contextmanager
def rendering_lock(output: Path):
    output.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock = output.with_name(output.name + ".render-lock")
    with lock.open("x", encoding="utf-8") as stream:
        stream.write(str(os.getpid()))
    try:
        yield
    finally:
        lock.unlink()


def render(plan: dict, output: Path) -> None:
    from ssh_wan.credentials import prepare_secrets
    from ssh_wan.node import render_node
    from ssh_wan.security import render_security

    output = private_path(output)
    marker = output / "bundle.json"
    if output.exists():
        require(output.is_dir() and not output.is_symlink(), "Invalid bundle directory")
        require(marker.is_file() and not marker.is_symlink(), "Existing directory has no protected bundle identity")
        old = json.loads(marker.read_text(encoding="utf-8"))
        require(old.get("instance_id") == plan["instance_id"] and
                old.get("configuration_sha256") == plan["configuration_sha256"],
                "Bundle identity/layout changed; use a new empty output and preserve old credentials")
        require(old.get("complete") is True and old.get("files") == tree_files(output),
                "Previous bundle is incomplete or changed; preserve it for review, do not adopt unknown files")
    else:
        output.mkdir(parents=True, mode=0o700)
        write_json(marker, {"instance_id": plan["instance_id"], "configuration_sha256": plan["configuration_sha256"],
                            "complete": False})
    with rendering_lock(output):
        write_json(marker, {"instance_id": plan["instance_id"], "configuration_sha256": plan["configuration_sha256"],
                            "complete": False})
        checked_known_hosts(plan)
        prepare_secrets(plan, output)
        for node in plan["nodes"]:
            render_node(plan, node, output)
        render_security(plan, output)
        write_json(output / "plan.json", plan)
        # A full controller bundle contains CA material: it is never a cloud deployment unit.
        write_json(marker, {"instance_id": plan["instance_id"], "configuration_sha256": plan["configuration_sha256"],
                            "complete": True, "controller_only": True, "files": tree_files(output)})


def public_plan(plan: dict) -> dict:
    return {"status": "experimental_plan", "instance_id": plan["instance_id"],
            "database_trust": "cloud_has_full_database_and_cluster_control",
            "remote_changes": False, "lan_mode_changed": False,
            "nodes": [{key: node[key] for key in ("name", "zone", "architecture", "bridge", "ports")} for node in plan["nodes"]],
            "tunnels": [{key: link[key] for key in ("name", "plane", "ssh_host", "ssh_port", "local_uid", "forwards")} for link in plan["tunnels"]],
            "gates": ["verified_host_keys", "node_firewall_before_services", "no_host_network",
                      "local_peer_admin_only", "watchdog_required", "isolated_acceptance_before_business"]}


def manifest(directory: Path, metadata: dict) -> None:
    files = {}
    for path in sorted(directory.rglob("*")):
        require(not path.is_symlink(), "Symlinks are not allowed in an export")
        if path.is_file():
            files[str(path.relative_to(directory)).replace(os.sep, "/")] = hashlib.sha256(path.read_bytes()).hexdigest()
    write_json(directory / "export.json", {**metadata, "files": files})


def export_bundle(bundle: Path, kind: str, name: str, output: Path) -> None:
    from ssh_wan.lifecycle import write_lifecycle
    bundle = private_path(bundle)
    valid_name(name, "export name")
    require(kind in ("node", "gateway"), "Unknown export kind")
    require((bundle / "bundle.json").is_file() and not (bundle / "bundle.json").is_symlink(), "Missing bundle identity")
    marker = json.loads((bundle / "bundle.json").read_text(encoding="utf-8"))
    require(marker.get("complete") is True, "Bundle generation did not complete")
    require(marker.get("files") == tree_files(bundle), "Bundle files changed or generation is incomplete")
    plan = validate_plan(json.loads((bundle / "plan.json").read_text(encoding="utf-8")))
    require(marker.get("instance_id") == plan["instance_id"] and
            marker.get("configuration_sha256") == plan["configuration_sha256"], "Bundle identity differs from its plan")
    node = next((item for item in plan["nodes"] if item["name"] == name), None)
    require(node is not None and (kind == "node" or node["zone"] == "home"), "Unknown node or gateway")
    output = private_path(output)
    require(not output.exists(), "Export directory already exists; preserve it or select a new empty path")
    output.mkdir(parents=True, mode=0o700)
    if kind == "node":
        shutil.copytree(bundle / "nodes" / name, output, dirs_exist_ok=True, symlinks=True)
        shutil.copytree(bundle / "security" / name, output / "security", symlinks=True)
    else:
        shutil.copytree(bundle / "gateways" / name, output, dirs_exist_ok=True, symlinks=True)
    # No controller CA, peer private keys, management identities, or full plan may leave here.
    forbidden = ("ca.key", "ca-key", "plan.json", "credentials.json")
    require(not any(path.name in forbidden for path in output.rglob("*")), "Controller material entered an export")
    metadata = {"schema_version": 1, "kind": kind, "name": name, "instance_id": plan["instance_id"],
                "configuration_sha256": plan["configuration_sha256"], "node": node,
                "destination": f"/opt/one-postgres-ha-wan/{plan['instance_id']}/{kind}-{name}"}
    write_lifecycle(output, metadata)
    manifest(output, metadata)


def main() -> int:
    parser = argparse.ArgumentParser(description="Experimental SSH-WAN boundary; does not adopt LAN deployments")
    sub = parser.add_subparsers(dest="command", required=True)
    init = sub.add_parser("init", help="Create a disabled private example")
    init.add_argument("--output", type=Path, default=PRIVATE / "config.json")
    for command in ("validate", "plan", "render"):
        command_parser = sub.add_parser(command)
        command_parser.add_argument("--config", type=Path, default=PRIVATE / "config.json")
        if command == "render":
            command_parser.add_argument("--output", type=Path, default=PRIVATE / "bundle")
    export = sub.add_parser("export", help="Create a least-privilege deployment unit")
    export.add_argument("--bundle", type=Path, default=PRIVATE / "bundle")
    export.add_argument("--kind", choices=("node", "gateway"), required=True)
    export.add_argument("--name", required=True)
    export.add_argument("--output", type=Path, required=True)
    for command in ("install", "uninstall", "status"):
        item = sub.add_parser(command, help="Operate an exported bundle locally, never via implicit SSH")
        item.add_argument("--bundle", type=Path, required=True)
        if command != "status":
            action = item.add_mutually_exclusive_group()
            action.add_argument("--plan", action="store_true")
            action.add_argument("--apply", action="store_true")
            item.add_argument("--confirm")
        if command == "uninstall":
            item.add_argument("--purge-data", action="store_true")
    args = parser.parse_args()
    if args.command == "init":
        target = private_path(args.output)
        require(not target.exists(), "Configuration already exists; it was preserved")
        example = json.loads((ROOT / "config" / "ssh-wan.example.json").read_text(encoding="utf-8"))
        example["instance_id"] = secrets.token_hex(8)
        write_json(target, example)
        print(json.dumps({"status": "private_example_created", "path": str(target), "enabled": False}))
    elif args.command in ("validate", "plan", "render"):
        plan = load_config(args.config)
        if args.command == "render":
            render(plan, args.output)
            print(json.dumps({"status": "bundle_rendered", "remote_changes": False, "controller_only": True}, indent=2))
        elif args.command == "plan":
            print(json.dumps(public_plan(plan), ensure_ascii=False, indent=2))
        else:
            print(json.dumps({"status": "configuration_valid", "remote_changes": False}, indent=2))
    elif args.command == "export":
        export_bundle(args.bundle, args.kind, args.name, args.output)
        print(json.dumps({"status": "single_role_exported", "kind": args.kind, "name": args.name}, indent=2))
    else:
        from ssh_wan.lifecycle import operate
        return operate(args.bundle, args.command, apply=getattr(args, "apply", False),
                       confirm=getattr(args, "confirm", None), purge=getattr(args, "purge_data", False))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (ConfigError, OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        raise SystemExit(2) from None
