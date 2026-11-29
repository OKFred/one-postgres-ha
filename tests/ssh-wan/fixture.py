"""Documentation-address fixtures; never loads the operator's inventory."""

from __future__ import annotations

import base64
from pathlib import Path
import struct


def raw_config(directory: Path) -> dict:
    public_blob = struct.pack(">I", 11) + b"ssh-ed25519" + struct.pack(">I", 32) + bytes(range(32))
    known = directory / "known_hosts"
    known.write_text(
        "cloud.example.test,remote.example.test ssh-ed25519 "
        + base64.b64encode(public_blob).decode()
        + "\n",
        encoding="utf-8",
    )
    return {
        "schema_version": 1,
        "cluster_name": "ssh-wan-fixture",
        "instance_id": "a1b2c3d4e5f60718",
        "experimental": True,
        "trust_cloud_database": True,
        "nodes": [
            {"name": "local", "zone": "home", "architecture": "arm64", "host_ip": "192.0.2.11",
             "gateway_ip": "192.0.2.1", "bridge_subnet": "172.29.61.0/24"},
            {"name": "cloud", "zone": "cloud", "architecture": "amd64", "host_ip": "198.51.100.20",
             "bridge_subnet": "172.29.62.0/24"},
            {"name": "remote", "zone": "home", "architecture": "arm64", "host_ip": "203.0.113.11",
             "gateway_ip": "203.0.113.1", "bridge_subnet": "172.29.63.0/24"},
        ],
        "ssh": {
            "cloud": {"host": "cloud.example.test", "port": 22, "endpoint_ips": ["198.51.100.20"],
                      "known_hosts_file": str(known)},
            "remote": {"host": "remote.example.test", "port": 58822, "endpoint_ips": ["203.0.113.20"],
                       "known_hosts_file": str(known)},
        },
        "tunnel_uid": 65320,
    }
