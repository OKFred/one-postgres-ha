"""Private, idempotent credentials for the isolated SSH-WAN experiment."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import tempfile


PASSWORDS = ("postgres-password", "replication-password", "rewind-password", "patroni-api-password")


def _name(value: str) -> str:
    if not re.fullmatch(r"[a-z][a-z0-9_-]{0,40}", value):
        raise ValueError("Unsafe node name")
    return value


def _identity(plan: dict) -> str:
    material = {
        "instance_id": plan["instance_id"],
        "cluster_name": plan["cluster_name"],
        "nodes": [
            {key: node[key] for key in ("id", "name", "zone", "host_ip", "bridge", "ports")}
            for node in plan["nodes"]
        ],
        "tunnels": [
            {key: link[key] for key in ("name", "home_node", "peer_node", "plane", "ssh_host", "ssh_port", "endpoint_ips", "local_uid", "forwards")}
            for link in plan.get("tunnels", [])
        ],
    }
    return hashlib.sha256(json.dumps(material, sort_keys=True).encode()).hexdigest()


def _directory(path: Path) -> None:
    if any(parent.is_symlink() for parent in (path, *path.parents)) or (path.exists() and not path.is_dir()):
        raise ValueError("Unsafe credential directory")
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.chmod(0o700)


def _write(path: Path, data: bytes, mode: int = 0o600) -> None:
    if path.exists() or path.is_symlink():
        raise ValueError("Refusing to overwrite a credential")
    with path.open("xb") as handle:
        handle.write(data)
    path.chmod(mode)


def _openssl(*args: str) -> bytes:
    executable = os.environ.get("OPENSSL", "openssl")
    result = subprocess.run([executable, *args], capture_output=True, check=False)
    if result.returncode:
        raise ValueError(f"OpenSSL {args[0]} operation failed; existing credentials were preserved")
    return result.stdout


def _ssh_keygen(*args: str) -> bytes:
    result = subprocess.run([os.environ.get("SSH_KEYGEN", "ssh-keygen"), *args], capture_output=True, check=False)
    if result.returncode:
        raise ValueError("SSH key operation failed; existing credentials were preserved")
    return result.stdout


def _origin(plan: dict, link: dict) -> str:
    if not re.fullmatch(r"[a-z][a-z0-9_-]{0,95}", link["name"]):
        raise ValueError("Unsafe tunnel name")
    return _name(next(node["name"] for node in plan["nodes"] if node["id"] == link["home_node"]))


def _known_hosts(plan: dict) -> dict[str, bytes]:
    result: dict[str, list[str]] = {}
    for link in plan.get("tunnels", []):
        origin = _origin(plan, link)
        source = Path(link["source_known_hosts"])
        _regular_file(source, 131072)
        text = source.read_text(encoding="utf-8")
        if "PRIVATE KEY" in text or "\x00" in text:
            raise ValueError("Expected verified public host keys")
        lines = result.setdefault(origin, [])
        for line in text.splitlines():
            if line.strip() and line not in lines:
                lines.append(line)
    merged = {origin: ("\n".join(lines) + "\n").encode() for origin, lines in result.items()}
    if any(not value.strip() or len(value) > 131072 for value in merged.values()):
        raise ValueError("Merged verified host keys must contain 1-131072 bytes")
    return merged


def _files(plan: dict) -> list[str]:
    paths = ["controller/secrets/ca.key", "controller/secrets/ca.crt"]
    for node in plan["nodes"]:
        prefix = f"nodes/{_name(node['name'])}/secrets/"
        paths.extend(prefix + name for name in (*PASSWORDS, "ca.crt", "etcd.key", "etcd.crt", "patroni.key", "patroni.crt"))
    origins = set()
    for link in plan.get("tunnels", []):
        origin = _origin(plan, link)
        origins.add(origin)
        paths.extend(f"gateways/{origin}/keys/{link['name']}{suffix}" for suffix in ("", ".pub"))
    paths.extend(f"gateways/{origin}/known_hosts" for origin in sorted(origins))
    return paths


def _regular_file(path: Path, maximum: int = 65536) -> None:
    if any(parent.is_symlink() for parent in (path, *path.parents)) or not path.is_file() or not 0 < path.stat().st_size <= maximum:
        raise ValueError("Missing, empty or unsafe existing credential; restore the original bundle")


def _verify(plan: dict, output: Path, manifest: dict) -> None:
    paths = _files(plan)
    if not isinstance(manifest, dict) or set(manifest) != {"schema_version", "identity", "sha256"}:
        raise ValueError("Invalid credential manifest structure")
    if manifest.get("schema_version") != 1 or manifest.get("identity") != _identity(plan):
        raise ValueError("Credential identity changed; existing credentials were not reset")
    if not isinstance(manifest.get("sha256"), dict) or set(manifest["sha256"]) != set(paths):
        raise ValueError("Incomplete credential manifest; restore the original bundle")
    for relative in paths:
        path = output / relative
        _regular_file(path, 131072 if path.name == "known_hosts" else 65536)
        if hashlib.sha256(path.read_bytes()).hexdigest() != manifest["sha256"][relative]:
            raise ValueError("Existing credential differs from its protected manifest")
    ca = output / "controller/secrets/ca.crt"
    _openssl("x509", "-in", str(ca), "-noout", "-checkend", "2592000")
    if _openssl("x509", "-in", str(ca), "-pubkey", "-noout") != _openssl("pkey", "-in", str(output / "controller/secrets/ca.key"), "-pubout"):
        raise ValueError("CA certificate and key do not match")
    for node in plan["nodes"]:
        directory = output / "nodes" / node["name"] / "secrets"
        for purpose in ("etcd", "patroni"):
            certificate, key = directory / f"{purpose}.crt", directory / f"{purpose}.key"
            _openssl("verify", "-CAfile", str(ca), str(certificate))
            _openssl("x509", "-in", str(certificate), "-noout", "-checkend", "2592000")
            _openssl("x509", "-in", str(certificate), "-noout", "-checkhost", f"{node['name']}.pgha.test")
            if _openssl("x509", "-in", str(certificate), "-pubkey", "-noout") != _openssl("pkey", "-in", str(key), "-pubout"):
                raise ValueError("Node certificate and private key do not match")
    for link in plan.get("tunnels", []):
        key = output / "gateways" / _origin(plan, link) / "keys" / link["name"]
        public = Path(str(key) + ".pub").read_bytes().split()
        derived = _ssh_keygen("-y", "-f", str(key)).split()
        if public[:2] != derived[:2] or len(public) < 2:
            raise ValueError("SSH key pair does not match")
    for origin, expected in _known_hosts(plan).items():
        if (output / "gateways" / origin / "known_hosts").read_bytes() != expected:
            raise ValueError("Verified host keys changed; explicit host-key rotation is required")


def _prepare_secrets(plan: dict, output: Path) -> None:
    for node in plan["nodes"]:
        _name(node["name"])
    manifest_path = output / "controller/secrets-manifest.json"
    if manifest_path.exists() or manifest_path.is_symlink():
        _regular_file(manifest_path)
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, UnicodeError) as exc:
            raise ValueError("Invalid credential manifest; existing files were preserved") from exc
        _verify(plan, output, manifest)
        return
    paths = _files(plan)
    known_hosts = _known_hosts(plan)
    if any((output / relative).exists() or (output / relative).is_symlink() for relative in paths):
        raise ValueError("Partial existing credentials without a completed manifest; restore or inspect them")
    stage = Path(tempfile.mkdtemp(prefix=".secrets-stage-", dir=output))
    try:
        ca_dir = stage / "controller/secrets"
        _directory(ca_dir)
        _openssl("req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes", "-sha256",
                 "-keyout", str(ca_dir / "ca.key"), "-out", str(ca_dir / "ca.crt"), "-days", "3650",
                 "-subj", f"/CN=pgha-{plan['instance_id']}", "-addext", "basicConstraints=critical,CA:TRUE",
                 "-addext", "keyUsage=critical,keyCertSign,cRLSign")
        replication = secrets.token_hex(32).encode() + b"\n"
        for node in plan["nodes"]:
            node_dir = stage / "nodes" / node["name"] / "secrets"
            _directory(node_dir)
            for password in PASSWORDS:
                _write(node_dir / password, replication if password == "replication-password" else secrets.token_hex(32).encode() + b"\n")
            shutil.copyfile(ca_dir / "ca.crt", node_dir / "ca.crt")
            for purpose in ("etcd", "patroni"):
                key, certificate = node_dir / f"{purpose}.key", node_dir / f"{purpose}.crt"
                request, extensions = stage / "node.csr", stage / "extensions"
                _openssl("req", "-new", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes",
                         "-keyout", str(key), "-out", str(request), "-subj", f"/CN={node['name']}-{purpose}")
                ips = ["127.0.0.1", node["bridge"]["etcd"], node["bridge"]["postgres"], node["bridge"]["gateway"]]
                extensions.write_text("basicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature\n"
                                      "extendedKeyUsage=serverAuth,clientAuth\nsubjectAltName=DNS:"
                                      + f"{node['name']}.pgha.test,DNS:localhost," + ",".join("IP:" + ip for ip in ips) + "\n", encoding="utf-8")
                _openssl("x509", "-req", "-sha256", "-in", str(request), "-CA", str(ca_dir / "ca.crt"),
                         "-CAkey", str(ca_dir / "ca.key"), "-set_serial", "0x" + secrets.token_hex(16),
                         "-out", str(certificate), "-days", "365", "-extfile", str(extensions))
        for origin, data in known_hosts.items():
            _directory(stage / "gateways" / origin)
            _write(stage / "gateways" / origin / "known_hosts", data, 0o644)
        for link in plan.get("tunnels", []):
            key = stage / "gateways" / _origin(plan, link) / "keys" / link["name"]
            _directory(key.parent)
            _ssh_keygen("-q", "-t", "ed25519", "-N", "", "-C", "", "-f", str(key))
        hashes = {}
        for relative in paths:
            source, target = stage / relative, output / relative
            private = source.suffix == ".key" or source.name in PASSWORDS or (source.parent.name == "keys" and source.suffix != ".pub")
            source.chmod(0o600 if private else 0o644)
            _directory(target.parent)
            if target.exists() or target.is_symlink():
                raise ValueError("Credential destination appeared while preparing the bundle")
            os.replace(source, target)
            hashes[relative] = hashlib.sha256(target.read_bytes()).hexdigest()
        _directory(manifest_path.parent)
        temporary_manifest = stage / "secrets-manifest.json"
        _write(temporary_manifest, (json.dumps({"schema_version": 1, "identity": _identity(plan), "sha256": hashes}, indent=2, sort_keys=True) + "\n").encode())
        os.replace(temporary_manifest, manifest_path)
    finally:
        # Only our own freshly-created staging directory can be removed.
        if stage.parent == output and stage.name.startswith(".secrets-stage-") and not stage.is_symlink():
            shutil.rmtree(stage)


def prepare_secrets(plan: dict, output: Path) -> None:
    """Generate once, or verify a complete bundle without changing its identity."""
    output = Path(output).absolute()
    _directory(output)
    lock = output / ".secrets.lock"
    try:
        descriptor = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError as exc:
        raise ValueError("Credential preparation is locked; inspect the existing operation before retrying") from exc
    try:
        _prepare_secrets(plan, output)
    finally:
        os.close(descriptor)
        lock.unlink()
