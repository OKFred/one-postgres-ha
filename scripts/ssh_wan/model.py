"""Validate trusted controller input before generating any shell or network rules."""

from __future__ import annotations

import hashlib
import ipaddress
import json
import re
from pathlib import Path


class ConfigError(ValueError):
    pass


def require(condition: bool, message: str) -> None:
    if not condition:
        raise ConfigError(message)


def ipv4(value: object, label: str) -> str:
    require(isinstance(value, str), f"{label}: expected an IPv4 address")
    try:
        address = ipaddress.IPv4Address(value)
    except ipaddress.AddressValueError as error:
        raise ConfigError(f"{label}: invalid IPv4 address") from error
    require(not (address.is_unspecified or address.is_multicast or address.is_loopback or address.is_link_local),
            f"{label}: wildcard, multicast, loopback and link-local addresses are forbidden")
    require(str(address) == value, f"{label}: use canonical IPv4 notation")
    return str(address)


def number(value: object, minimum: int, maximum: int, label: str) -> int:
    require(type(value) is int and minimum <= value <= maximum,
            f"{label}: expected an integer between {minimum} and {maximum}")
    return value


def name(value: object, label: str) -> str:
    require(isinstance(value, str) and re.fullmatch(r"[a-z][a-z0-9-]{0,30}", value) is not None,
            f"{label}: use a lowercase DNS label")
    return value


def endpoint(raw: object, label: str, config_dir: Path) -> dict:
    require(isinstance(raw, dict), f"{label}: expected an object")
    require(set(raw) <= {"host", "port", "endpoint_ips", "known_hosts_file"}, f"{label}: unknown setting")
    host = raw.get("host")
    require(isinstance(host, str) and len(host) <= 253 and
            re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?", host) is not None,
            f"{label}: invalid SSH hostname")
    require(".." not in host and not host.startswith("-"), f"{label}: unsafe SSH hostname")
    addresses = raw.get("endpoint_ips")
    require(isinstance(addresses, list) and 1 <= len(addresses) <= 8, f"{label}: explicit endpoint_ips are required")
    addresses = [ipv4(value, f"{label}.endpoint_ips") for value in addresses]
    require(len(set(addresses)) == len(addresses), f"{label}: duplicate endpoint IP")
    known = raw.get("known_hosts_file")
    require(isinstance(known, str) and known and "\n" not in known and "\r" not in known,
            f"{label}: a verified known_hosts_file is required")
    path = Path(known)
    if not path.is_absolute():
        path = config_dir / path
    return {"host": host, "port": number(raw.get("port", 22), 1, 65535, f"{label}.port"),
            "endpoint_ips": addresses, "known_hosts_file": str(path.absolute())}


def normalize_config(raw: object, config_dir: Path | None = None) -> dict:
    require(isinstance(raw, dict), "Configuration must be a JSON object")
    allowed = {"schema_version", "cluster_name", "instance_id", "experimental", "trust_cloud_database",
               "nodes", "ssh", "tunnel_uid", "postgres_memory_mb", "etcd_memory_mb",
               "shared_buffers_mb", "max_connections", "images"}
    require(set(raw) <= allowed, "Unknown configuration setting")
    require(type(raw.get("schema_version")) is int and raw["schema_version"] == 1, "Only schema_version 1 is supported")
    require(raw.get("experimental") is True, "Set experimental=true after reading the SSH-WAN limitations")
    require(raw.get("trust_cloud_database") is True,
            "Cloud membership requires accepting full database content and cluster-control trust")
    cluster = name(raw.get("cluster_name"), "cluster_name")
    identity = raw.get("instance_id")
    require(isinstance(identity, str) and re.fullmatch(r"[0-9a-f]{16}", identity) is not None,
            "instance_id must be a persistent 16-character lowercase hexadecimal value")
    nodes = raw.get("nodes")
    require(isinstance(nodes, list) and len(nodes) == 3, "The experimental topology requires exactly three data/etcd nodes")
    resolved = []
    for index, item in enumerate(nodes, 1):
        require(isinstance(item, dict), "Each node must be an object")
        require(set(item) <= {"name", "zone", "architecture", "host_ip", "gateway_ip", "bridge_subnet"},
                "Unknown node setting")
        node_name = name(item.get("name"), "node.name")
        expected_zone = "cloud" if index == 2 else "home"
        require(item.get("zone") == expected_zone, "Node order is local home, cloud, remote home; do not reorder an installed instance")
        architecture = item.get("architecture")
        require(architecture in ("arm64", "amd64"), "Node architecture must be arm64 or amd64")
        host_ip = ipv4(item.get("host_ip"), "node.host_ip")
        try:
            subnet = ipaddress.IPv4Network(item.get("bridge_subnet"), strict=True)
        except (ValueError, TypeError) as error:
            raise ConfigError("bridge_subnet must be a canonical private IPv4 /24") from error
        require(subnet.prefixlen == 24 and any(subnet.subnet_of(ipaddress.ip_network(private))
                for private in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")),
                "bridge_subnet must be an RFC1918 IPv4 /24")
        bridge = {"subnet": str(subnet), "gateway": str(subnet[1]), "postgres": str(subnet[10]),
                  "etcd": str(subnet[11]), "health": str(subnet[12])}
        gateway = bridge["gateway"] if expected_zone == "cloud" else ipv4(item.get("gateway_ip"), "node.gateway_ip")
        if expected_zone == "cloud":
            require(item.get("gateway_ip", gateway) == gateway, "Cloud gateway_ip is its private Docker bridge gateway")
        require(ipaddress.IPv4Address(host_ip) not in subnet, "Node host_ip must not overlap its Docker subnet")
        if expected_zone == "home":
            require(host_ip != gateway and ipaddress.IPv4Address(gateway) not in subnet,
                    "Home router must be distinct from the PG host and its Docker bridge")
        resolved.append({"id": index, "name": node_name, "zone": expected_zone, "architecture": architecture,
                         "host_ip": host_ip, "gateway_ip": gateway, "bridge": bridge,
                         "logical_dns": f"{node_name}.pgha.test", "bridge_name": f"pgw{identity[:8]}{index}",
                         "ports": {"postgres": 54330 + index, "health": 58080 + index,
                                   "etcd_client": 23790 + index, "etcd_peer": 23890 + index}})
    require(len({node["name"] for node in resolved}) == 3, "Node names must be unique")
    require(len({node["host_ip"] for node in resolved}) == 3, "Node host addresses must be unique")
    for left in range(3):
        for node in resolved:
            require(ipaddress.ip_address(node["host_ip"]) not in ipaddress.ip_network(resolved[left]["bridge"]["subnet"]),
                    "A node address overlaps a Docker subnet")
            if node["zone"] == "home":
                require(ipaddress.ip_address(node["gateway_ip"]) not in ipaddress.ip_network(resolved[left]["bridge"]["subnet"]),
                        "A home gateway overlaps a Docker subnet")
        for right in range(left + 1, 3):
            require(not ipaddress.ip_network(resolved[left]["bridge"]["subnet"]).overlaps(
                ipaddress.ip_network(resolved[right]["bridge"]["subnet"])), "Docker subnets must not overlap")
    ssh = raw.get("ssh")
    require(isinstance(ssh, dict) and set(ssh) == {"cloud", "remote"}, "ssh must define cloud and remote endpoints")
    endpoints = {key: endpoint(value, f"ssh.{key}", config_dir or Path.cwd()) for key, value in ssh.items()}
    uid = number(raw.get("tunnel_uid", 65320), 10000, 65533, "tunnel_uid")
    tunnels = []
    for origin_id, peer_id, endpoint_key in ((1, 2, "cloud"), (3, 2, "cloud"), (1, 3, "remote")):
        origin, peer = resolved[origin_id - 1], resolved[peer_id - 1]
        settings = endpoints[endpoint_key]
        for plane, kinds in (("data", ("postgres",)), ("control", ("health", "etcd_client", "etcd_peer"))):
            tunnel_name = f"{origin['name']}-{peer['name']}-{plane}"
            forwards = []
            target = peer["bridge"]["gateway"] if peer["zone"] == "cloud" else peer["host_ip"]
            for kind in kinds:
                forwards.append({"direction": "L", "listen_ip": origin["gateway_ip"],
                                 "listen_port": peer["ports"][kind], "target_ip": target,
                                 "target_port": peer["ports"][kind]})
                forwards.append({"direction": "R", "listen_ip": peer["gateway_ip"],
                                 "listen_port": origin["ports"][kind], "target_ip": origin["host_ip"],
                                 "target_port": origin["ports"][kind]})
            tunnels.append({"name": tunnel_name, "home_node": origin_id, "peer_node": peer_id, "plane": plane,
                            "ssh_host": settings["host"], "ssh_port": settings["port"],
                            "endpoint_ips": settings["endpoint_ips"], "source_known_hosts": settings["known_hosts_file"],
                            "ssh_user": f"pgw{identity[:8]}", "local_user": f"pgw{identity[:8]}", "local_uid": uid,
                            "key_file": f"keys/{tunnel_name}", "known_hosts_file": "known_hosts", "forwards": forwards})
    images = raw.get("images", {})
    require(isinstance(images, dict) and set(images) <= {"postgres", "etcd", "haproxy"}, "Unknown image override")
    for image in images.values():
        require(isinstance(image, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/:@-]{0,300}", image) is not None,
                "Invalid container image reference")
        require("@sha256:" in image or re.fullmatch(r"one-postgres-ha[a-z0-9_-]*:[A-Za-z0-9._-]+", image) is not None,
                "Images must use an index digest or a locally built project tag")
        if "@sha256:" in image:
            require(re.fullmatch(r".+@sha256:[a-f0-9]{64}", image) is not None, "Invalid image digest")
    plan = {"schema_version": 1, "cluster_name": cluster, "instance_id": identity,
            "experimental": True, "trust_cloud_database": True, "nodes": resolved, "tunnels": tunnels,
            "ssh": endpoints, "tunnel_uid": uid, "images": images,
            "postgres_memory_mb": number(raw.get("postgres_memory_mb", 768), 512, 8192, "postgres_memory_mb"),
            "etcd_memory_mb": number(raw.get("etcd_memory_mb", 128), 128, 2048, "etcd_memory_mb"),
            "shared_buffers_mb": number(raw.get("shared_buffers_mb", 128), 32, 2048, "shared_buffers_mb"),
            "max_connections": number(raw.get("max_connections", 50), 10, 200, "max_connections")}
    require(plan["shared_buffers_mb"] <= plan["postgres_memory_mb"] // 4,
            "shared_buffers_mb must not exceed one quarter of the PG memory limit")
    plan["configuration_sha256"] = hashlib.sha256(json.dumps(plan, sort_keys=True).encode()).hexdigest()
    return plan


def validate_plan(plan: object) -> dict:
    """Regenerate derived values rather than trusting a saved plan's paths or forwards."""
    require(isinstance(plan, dict), "Invalid saved plan")
    try:
        raw = {key: plan[key] for key in ("schema_version", "cluster_name", "instance_id", "experimental",
               "trust_cloud_database", "ssh", "tunnel_uid", "postgres_memory_mb", "etcd_memory_mb",
               "shared_buffers_mb", "max_connections", "images")}
        raw["nodes"] = [{**{key: node[key] for key in ("name", "zone", "architecture", "host_ip", "gateway_ip")},
                          "bridge_subnet": node["bridge"]["subnet"]} for node in plan["nodes"]]
        regenerated = normalize_config(raw)
    except (KeyError, TypeError) as error:
        raise ConfigError("Invalid saved plan structure") from error
    require(regenerated == plan, "Saved plan or derived forwarding layout was changed")
    return regenerated


def load_config(path: Path) -> dict:
    require(path.is_file() and not path.is_symlink(), "Configuration must be a regular file, not a symlink")
    require(path.stat().st_size <= 65536, "Configuration is too large")
    def unique_pairs(pairs: list) -> dict:
        result = {}
        for key, value in pairs:
            require(key not in result, "Duplicate JSON setting")
            result[key] = value
        return result
    try:
        data = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique_pairs)
    except (UnicodeError, json.JSONDecodeError) as error:
        raise ConfigError("Configuration must contain valid UTF-8 JSON") from error
    return normalize_config(data, path.parent)
