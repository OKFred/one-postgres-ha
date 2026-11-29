"""Render the home-enforced boundary for the experimental SSH transport."""

from __future__ import annotations

import ipaddress
import os
from pathlib import Path
import re
import shlex
import shutil


RUNTIME = Path(__file__).with_name("runtime")
OWNER_LABEL = "io.one-postgres-ha.ssh-wan"
NODE_LABEL = "io.one-postgres-ha.node"


def _name(value: object, maximum: int = 63) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[a-z][a-z0-9_-]*", value) or len(value) > maximum:
        raise ValueError("Unsafe security bundle name")
    return value


def _ip(value: object) -> str:
    address = ipaddress.IPv4Address(str(value))
    if address.is_unspecified or address.is_multicast or int(address) == 0xFFFFFFFF:
        raise ValueError("Unsafe security destination")
    return str(address)


def _port(value: object) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or not 1024 <= value <= 65535:
        raise ValueError("Security service port must be unprivileged")
    return value


def _ssh_port(value: object) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or not 1 <= value <= 65535:
        raise ValueError("Invalid SSH endpoint port")
    return value


def _write(path: Path, content: str, owner: str, executable: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if path.parent.is_symlink() or path.is_symlink():
        raise ValueError("Security output must not be a symlink")
    header = f"# pgha-wan {owner}\n"
    if content.startswith("#!"):
        first, content = content.split("\n", 1)
        content = first + "\n" + header + content
    else:
        content = header + content
    if path.exists() and (not path.is_file() or header.strip() not in path.read_text(encoding="utf-8").splitlines()[:2]):
        raise ValueError("Refusing to replace an unowned security file")
    temporary = path.with_name(path.name + ".new")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(content)
        os.chmod(temporary, 0o700 if executable else 0o600)
        os.replace(temporary, path)
    finally:
        if temporary.exists():
            temporary.unlink()


def _vars(values: dict[str, object]) -> str:
    return "".join(f"{key}={shlex.quote(str(value))}\n" for key, value in values.items())


def _rule(chain: str, marker: str, args: str) -> str:
    return f'-A {chain} {args} -m comment --comment "{marker}" -j ACCEPT\n'


def _node_rules(plan: dict, node: dict, chain: str, marker: str) -> str:
    bridge = f"pgw{plan['instance_id'][:8]}{node['id']}"
    pg, etcd, health = (_ip(node["bridge"][key]) for key in ("postgres", "etcd", "health"))
    router = _ip(node["gateway_ip"])
    gateway = _ip(node["bridge"]["gateway"])
    result = _rule(chain, marker, "-m conntrack --ctstate ESTABLISHED,RELATED --ctdir REPLY")
    result += _rule(chain, marker, f"-i {bridge} -s {pg}/32 -d {etcd}/32 -p tcp --dport 2379")
    result += _rule(chain, marker, f"-i {bridge} -s {health}/32 -d {pg}/32 -p tcp --dport 8008")
    for peer in plan["nodes"]:
        destination = gateway if peer["id"] == node["id"] else router
        for key in ("postgres", "health", "etcd_client"):
            result += _rule(chain, marker, f"-i {bridge} -s {pg}/32 -d {destination}/32 -p tcp --dport {_port(peer['ports'][key])}")
        result += _rule(chain, marker, f"-i {bridge} -s {etcd}/32 -d {destination}/32 -p tcp --dport {_port(peer['ports']['etcd_peer'])}")
    # Published Docker ports are DNATed before DOCKER-USER: match the container destination.
    for source in sorted({router, gateway}):
        for destination, port in ((pg, 5433), (etcd, 2379), (etcd, 2380), (health, 8080)):
            result += _rule(chain, marker, f"-o {bridge} -s {source}/32 -d {destination}/32 -p tcp --dport {port}")
    return result + f'-A {chain} -m comment --comment "{marker}" -j REJECT\n'


def _render_node(plan: dict, node: dict, output: Path) -> None:
    instance = plan["instance_id"]
    name = _name(node["name"])
    suffix = instance[:8] + str(node["id"])
    owner = f"{instance}:{name}"
    chain, input_chain = f"PGW{suffix}F", f"PGW{suffix}I"
    marker = f"pgha-wan:{owner}"
    bridge = f"pgw{suffix}"
    destination = output / "security" / name
    _write(destination / "node.vars", _vars({
        "INSTANCE": instance, "NODE": name,
        "NETWORK": node.get("network_name", f"{plan['cluster_name']}-{instance[:8]}-{name}"), "BRIDGE": bridge,
        "CHAIN": chain, "INPUT_CHAIN": input_chain, "MARKER": marker,
        "OWNER_LABEL": OWNER_LABEL, "NODE_LABEL": NODE_LABEL,
    }), owner)
    rules = "*filter\n" + f":{chain} - [0:0]\n:{input_chain} - [0:0]\n-F {chain}\n-F {input_chain}\n"
    rules += _node_rules(plan, node, chain, marker)
    # Container-to-host traffic does not traverse DOCKER-USER.
    rules += _rule(input_chain, marker, "-m conntrack --ctstate ESTABLISHED,RELATED --ctdir REPLY")
    for source, allowed in ((node["bridge"]["postgres"], ("postgres", "health", "etcd_client")), (node["bridge"]["etcd"], ("etcd_peer",))):
        for peer in plan["nodes"]:
            for key in allowed:
                rules += _rule(input_chain, marker, f"-s {_ip(source)}/32 -d {_ip(node['bridge']['gateway'])}/32 -p tcp --dport {_port(peer['ports'][key])}")
    rules += f'-A {input_chain} -m comment --comment "{marker}" -j REJECT\n'
    _write(destination / "rules.v4", rules, owner)
    v6 = "*filter\n" + f":{chain} - [0:0]\n:{input_chain} - [0:0]\n-F {chain}\n-F {input_chain}\n"
    v6 += f'-A {chain} -m comment --comment "{marker}" -j REJECT\n-A {input_chain} -m comment --comment "{marker}" -j REJECT\n'
    _write(destination / "rules.v6", v6, owner)
    _write(destination / "node-firewall.sh", (RUNTIME / "node-firewall.sh").read_text(encoding="utf-8"), owner, True)


def _render_gateway(plan: dict, node: dict, output: Path) -> None:
    instance = plan["instance_id"]
    name = _name(node["name"])
    owner = f"{instance}:{name}"
    destination = output / "gateways" / name
    tunnels = [t for t in plan["tunnels"] if t["home_node"] == node["id"]]
    if not tunnels:
        return
    uid = tunnels[0]["local_uid"]
    user = _name(tunnels[0]["local_user"])
    if not isinstance(uid, int) or not 1000 <= uid <= 65533 or any(t["local_uid"] != uid or t["local_user"] != user for t in tunnels):
        raise ValueError("Gateway requires one dedicated non-root identity")
    _write(destination / "gateway.vars", _vars({
        "INSTANCE": instance, "NODE": name, "TABLE": f"pgw_{instance[:8]}_{node['id']}",
        "MARKER": f"pgha-wan:{owner}", "LOCAL_UID": uid, "LOCAL_USER": user,
        "DNS_ADDRESS": "127.0.0.1", "SERVICE": f"pgw-{instance[:8]}-{node['id']}",
        "INSTALL_ROOT": f"/opt/one-postgres-ha-wan/{instance}/gateway-{name}",
    }), owner)
    for tunnel in tunnels:
        tunnel_name = _name(tunnel["name"], 128)
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]*", tunnel["ssh_host"]):
            raise ValueError("Unsafe SSH hostname")
        args = []
        for forward in tunnel["forwards"]:
            if forward["direction"] not in ("L", "R"):
                raise ValueError("Only fixed local and reverse forwards are supported")
            args.extend(["-" + forward["direction"], f"{_ip(forward['listen_ip'])}:{_port(forward['listen_port'])}:{_ip(forward['target_ip'])}:{_port(forward['target_port'])}"])
        _write(destination / "tunnels" / f"{tunnel_name}.vars", _vars({
            "TUNNEL": tunnel_name, "SSH_HOST": tunnel["ssh_host"], "SSH_PORT": _ssh_port(tunnel["ssh_port"]),
            "SSH_USER": _name(tunnel["ssh_user"]), "KEY_FILE": "keys/" + tunnel_name,
            "ENDPOINT_IPS": " ".join(_ip(a) for a in tunnel["endpoint_ips"]),
            "FORWARD_ARGS": " ".join(args),
        }), owner)
        targets = sorted({(_ip(f["target_ip"]), _port(f["target_port"])) for f in tunnel["forwards"] if f["direction"] == "R"})
        _write(destination / "tunnels" / f"{tunnel_name}.targets", "".join(f"{ip} {port}\n" for ip, port in targets), owner)
    for template in ("gateway-firewall.sh", "run-tunnel.sh", "endpoint-refresh.sh", "gateway-install.sh", "procd-fw", "procd-ssh"):
        content = (RUNTIME / template).read_text(encoding="utf-8")
        content = content.replace("@INSTALL_ROOT@", f"/opt/one-postgres-ha-wan/{instance}/gateway-{name}")
        content = content.replace("@SERVICE@", f"pgw-{instance[:8]}-{node['id']}")
        _write(destination / template, content, owner, True)


def _render_sshd(plan: dict, output: Path) -> None:
    for peer in plan["nodes"]:
        incoming = [t for t in plan["tunnels"] if t["peer_node"] == peer["id"]]
        if not incoming:
            continue
        groups: dict[str, list] = {}
        for tunnel in incoming:
            groups.setdefault(_name(tunnel["ssh_user"]), []).append(tunnel)
        body = ""
        authorizations = ""
        for user, tunnels in groups.items():
            opens = sorted({f"{_ip(f['target_ip'])}:{_port(f['target_port'])}" for t in tunnels for f in t["forwards"] if f["direction"] == "L"})
            listens = sorted({f"{_ip(f['listen_ip'])}:{_port(f['listen_port'])}" for t in tunnels for f in t["forwards"] if f["direction"] == "R"})
            body += f"Match User {user}\n    AuthenticationMethods publickey\n    PasswordAuthentication no\n    KbdInteractiveAuthentication no\n    MaxSessions 0\n    PermitTTY no\n    AllowAgentForwarding no\n    X11Forwarding no\n    PermitTunnel no\n    PermitUserRC no\n    AllowStreamLocalForwarding no\n    AllowTcpForwarding yes\n    GatewayPorts clientspecified\n    PermitOpen {' '.join(opens) or 'none'}\n    PermitListen {' '.join(listens) or 'none'}\nMatch all\n"
            for tunnel in tunnels:
                options = ['restrict', 'port-forwarding']
                options += [f'permitopen="{_ip(f["target_ip"])}:{_port(f["target_port"])}"' for f in tunnel["forwards"] if f["direction"] == "L"]
                options += [f'permitlisten="{_ip(f["listen_ip"])}:{_port(f["listen_port"])}"' for f in tunnel["forwards"] if f["direction"] == "R"]
                # Public key is appended by the trusted installer, not copied from cloud state.
                authorizations += f"{tunnel['name']}\t{','.join(options)}\n"
        owner = f"{plan['instance_id']}:{_name(peer['name'])}"
        destination = output / "security" / peer["name"]
        server_root = f"/etc/one-postgres-ha-wan/{plan['instance_id']}/ssh-{peer['name']}"
        body = body.replace("    MaxSessions 0\n", f"    MaxSessions 0\n    AuthorizedKeysFile {server_root}/authorized_keys\n")
        _write(destination / "sshd.conf", body, owner)
        _write(destination / "authorized-key-options.tsv", authorizations, owner)
        users = sorted(groups)
        if len(users) != 1:
            raise ValueError("One dedicated SSH server identity is required per instance")
        _write(destination / "ssh.vars", _vars({
            "INSTANCE": plan["instance_id"], "NODE": peer["name"], "SSH_USER": users[0],
            "LOCAL_UID": plan["tunnel_uid"], "MARKER": f"pgha-wan:{owner}",
            "SERVER_ROOT": server_root, "SSHD_CONFIG": "/etc/ssh/sshd_config",
            "GATEWAY_SERVICE": f"pgw-{plan['instance_id'][:8]}-{peer['id']}",
        }), owner)
        _write(destination / "ssh-server-install.sh", (RUNTIME / "ssh-server-install.sh").read_text(encoding="utf-8"), owner, True)
        for tunnel in incoming:
            origin = next(node for node in plan["nodes"] if node["id"] == tunnel["home_node"])
            source = output / "gateways" / origin["name"] / "keys" / f"{tunnel['name']}.pub"
            if not source.is_file() or source.is_symlink():
                raise ValueError("Prepare and verify dedicated tunnel keys before rendering authorization")
            key = source.read_text(encoding="utf-8").strip().split()
            if len(key) < 2 or key[0] != "ssh-ed25519" or not re.fullmatch(r"[A-Za-z0-9+/=]+", key[1]):
                raise ValueError("Dedicated tunnel requires an ed25519 public key")
            target = destination / "public-keys" / source.name
            target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            if target.is_symlink() or (target.exists() and target.read_bytes() != source.read_bytes()):
                raise ValueError("Existing public authorization differs from its source")
            shutil.copyfile(source, target)
            target.chmod(0o644)
        if peer["zone"] == "home":
            receiver = output / "gateways" / peer["name"] / "ssh-server"
            if receiver.is_symlink():
                raise ValueError("Unsafe gateway SSH receiver directory")
            receiver.mkdir(parents=True, exist_ok=True, mode=0o700)
            for source in destination.rglob("*"):
                if source.is_file() and (source.name in {"sshd.conf", "authorized-key-options.tsv", "ssh.vars", "ssh-server-install.sh"} or source.parent.name == "public-keys"):
                    target = receiver / source.relative_to(destination)
                    if target.is_symlink():
                        raise ValueError("Unsafe gateway SSH receiver file")
                    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                    shutil.copyfile(source, target)
                    target.chmod(0o700 if source.name == "ssh-server-install.sh" else 0o600)


def render_security(plan: dict, output: Path) -> None:
    """Write generated policy only; never change the controller's network."""
    if not re.fullmatch(r"[a-f0-9]{16}", plan["instance_id"]):
        raise ValueError("Unsafe instance identity")
    if sorted(node["id"] for node in plan["nodes"]) != [1, 2, 3]:
        raise ValueError("Exactly three stable node IDs are required")
    for node in plan["nodes"]:
        _render_node(plan, node, output)
        if node["zone"] == "home":
            _render_gateway(plan, node, output)
    _render_sshd(plan, output)
