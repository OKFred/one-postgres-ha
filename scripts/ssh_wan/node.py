"""Render isolated, non-root PG/etcd services without changing LAN templates."""

from __future__ import annotations

import json
from pathlib import Path
import re


def _write(path: Path, text: str, mode: int = 0o644) -> None:
    if any(parent.is_symlink() for parent in (path, *path.parents)) or (path.exists() and not path.is_file()):
        raise ValueError("Unsafe generated configuration path")
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = path.with_name(path.name + ".new")
    if temporary.exists() or temporary.is_symlink():
        raise ValueError("Unfinished generated configuration; inspect it before retrying")
    temporary.write_text(text, encoding="utf-8", newline="\n")
    temporary.chmod(mode)
    temporary.replace(path)


def _json(path: Path, value: dict, mode: int = 0o644) -> None:
    # JSON is valid YAML and keeps all external values quoted without a new dependency.
    _write(path, json.dumps(value, indent=2) + "\n", mode)


def _versions(plan: dict) -> dict:
    root = Path(__file__).resolve().parents[2]
    values = dict(line.split("=", 1) for line in (root / "config/versions.env").read_text().splitlines() if line and not line.startswith("#"))
    images = {"postgres": values["POSTGRES_HA_IMAGE"], "etcd": values["ETCD_IMAGE"], "haproxy": values["HAPROXY_IMAGE"]}
    images.update(plan.get("images", {}))
    for image in images.values():
        if not isinstance(image, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/:@-]*", image):
            raise ValueError("Invalid image reference")
    return images


def _mount(source: str, target: str, writable: bool = False) -> dict:
    return {"type": "bind", "source": source, "target": target, "read_only": not writable,
            "bind": {"create_host_path": False}}


def _service(image: str, uid: int, memory: int, labels: dict) -> dict:
    return {"image": image, "user": f"{uid}:{uid}", "restart": "on-failure:5", "init": True,
            "read_only": True, "cap_drop": ["ALL"], "security_opt": ["no-new-privileges:true"],
            "dns": ["127.0.0.1"], "dns_search": ["."], "dns_opt": ["timeout:1", "attempts:1"],
            "mem_limit": f"{memory}m", "labels": labels,
            "logging": {"driver": "json-file", "options": {"max-size": "10m", "max-file": "3"}}}


def _published(node: dict, kind: str, internal: int) -> list[str]:
    addresses = [node["bridge"]["gateway"]]
    if node["zone"] == "home":
        addresses.append(node["host_ip"])
    else:
        addresses.append("127.0.0.1")
    return [f"{ip}:{node['ports'][kind]}:{internal}" for ip in dict.fromkeys(addresses)]


def _patroni(plan: dict, node: dict) -> dict:
    host = f"{node['name']}.pgha.test"
    bridge = node["bridge"]
    hosts = [f"{peer['name']}.pgha.test:{peer['ports']['etcd_client']}" for peer in plan["nodes"]]
    # TCP admin is deliberately rejected even though the legacy entrypoint needs a local password file.
    hba = ["local all postgres peer", "local replication replicator scram-sha-256", "local all all reject",
           "host all postgres 0.0.0.0/0 reject", "host all rewind_user 0.0.0.0/0 reject",
           f"host replication replicator {bridge['subnet']} scram-sha-256",
           f"host replication replicator {node['gateway_ip']}/32 scram-sha-256",
           "host all replicator 0.0.0.0/0 reject",
           "host all all 0.0.0.0/0 reject", "host all all ::0/0 reject"]
    return {
        "scope": plan["cluster_name"], "namespace": "/service/", "name": node["name"],
        "restapi": {"listen": "0.0.0.0:8008", "connect_address": f"{host}:{node['ports']['health']}",
                    "authentication": {"username": "admin"}},
        "ctl": {"authentication": {"username": "admin"}},
        "etcd3": {"hosts": hosts, "protocol": "https", "cacert": "/run/secrets/ca.crt",
                  "cert": "/run/secrets/patroni.crt", "key": "/run/secrets/patroni.key"},
        "bootstrap": {"dcs": {"ttl": 30, "loop_wait": 5, "retry_timeout": 5,
                                  "synchronous_mode": True, "synchronous_mode_strict": True,
                                  "synchronous_node_count": 1, "check_timeline": True,
                                  "maximum_lag_on_failover": 1048576,
                                  "postgresql": {"use_pg_rewind": False, "use_slots": True,
                                                 "parameters": {"synchronous_commit": "on", "wal_level": "replica",
                                                                "wal_log_hints": "on", "max_wal_senders": 16,
                                                                "max_replication_slots": 16, "max_slot_wal_keep_size": "4GB",
                                                                "wal_keep_size": "1GB", "max_connections": plan.get("max_connections", 50),
                                                                "shared_buffers": f"{plan.get('shared_buffers_mb', 128)}MB", "work_mem": "4MB",
                                                                "maintenance_work_mem": "32MB", "password_encryption": "scram-sha-256"}}},
                      "initdb": [{"encoding": "UTF8"}, "data-checksums", {"auth-host": "scram-sha-256"}, {"auth-local": "peer"}]},
        "postgresql": {"bin_dir": "/usr/lib/postgresql/17/bin", "listen": "0.0.0.0:5433",
                       "connect_address": f"{host}:{node['ports']['postgres']}", "data_dir": "/var/lib/postgresql/data",
                       "pgpass": "/tmp/patroni.pgpass", "use_unix_socket": True, "use_unix_socket_repl": True,
                       "authentication": {"superuser": {"username": "postgres"}, "replication": {"username": "replicator"}},
                       "create_replica_methods": ["basebackup"],
                       "remove_data_directory_on_rewind_failure": False, "remove_data_directory_on_diverged_timelines": False,
                       "basebackup": {"max-rate": "5M", "checkpoint": "spread"},
                       "parameters": {"unix_socket_directories": "/run/postgresql"}, "pg_hba": hba},
        "watchdog": {"mode": "required", "device": "/dev/watchdog", "safety_margin": -1},
        "tags": {"nofailover": False, "nosync": False, "noloadbalance": False,
                 "sync_priority": 20 if node["id"] in (1, 2) else 10},
    }


def _etcd(plan: dict, node: dict) -> dict:
    host = f"{node['name']}.pgha.test"
    transport = {"cert-file": "/run/secrets/etcd.crt", "key-file": "/run/secrets/etcd.key",
                 "trusted-ca-file": "/run/secrets/ca.crt", "client-cert-auth": True}
    return {"name": node["name"], "data-dir": "/etcd-data", "listen-client-urls": "https://0.0.0.0:2379",
            "advertise-client-urls": f"https://{host}:{node['ports']['etcd_client']}",
            "listen-peer-urls": "https://0.0.0.0:2380",
            "initial-advertise-peer-urls": f"https://{host}:{node['ports']['etcd_peer']}",
            "initial-cluster": ",".join(f"{peer['name']}=https://{peer['name']}.pgha.test:{peer['ports']['etcd_peer']}" for peer in plan["nodes"]),
            "initial-cluster-token": plan["instance_id"], "initial-cluster-state": "new", "strict-reconfig-check": True,
            "quota-backend-bytes": 67108864, "auto-compaction-mode": "periodic", "auto-compaction-retention": "1h",
            "client-transport-security": dict(transport), "peer-transport-security": dict(transport)}


def render_node(plan: dict, node: dict, output: Path) -> None:
    if not re.fullmatch(r"[a-z][a-z0-9_-]{0,40}", node["name"]) or node["architecture"] not in ("arm64", "amd64"):
        raise ValueError("Invalid node identity")
    directory = Path(output) / "nodes" / node["name"]
    if any(parent.is_symlink() for parent in (directory, *directory.parents)):
        raise ValueError("Unsafe node output directory")
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    directory.chmod(0o700)
    images = _versions(plan)
    labels = {"io.one-postgres-ha.ssh-wan": plan["instance_id"], "io.one-postgres-ha.node": node["name"]}
    network_name = f"{plan['cluster_name']}-{plan['instance_id'][:8]}-{node['name']}"
    bridge_name = f"pgw{plan['instance_id'][:8]}{node['id']}"
    aliases = {f"{peer['name']}.pgha.test": node["bridge"]["gateway"] if peer["id"] == node["id"] else node["gateway_ip"] for peer in plan["nodes"]}
    pg = _service(images["postgres"], 999, plan.get("postgres_memory_mb", 768), labels)
    pg.update({"platform": "linux/" + node["architecture"], "cpus": 2.0, "stop_grace_period": "120s", "shm_size": "256m",
               "extra_hosts": aliases, "environment": {"PATRONI_CONFIG_FILE": "/config/patroni.yml", "PGDATA": "/var/lib/postgresql/data",
                                                        "PATRONI_HEALTHCHECK_URL": "http://127.0.0.1:8008/liveness", "PGHOST": "/run/postgresql"},
               "command": ["patroni", "/config/patroni.yml"], "ports": _published(node, "postgres", 5433),
               "volumes": [_mount("./config/patroni.yml", "/config/patroni.yml"), _mount("./data/postgres", "/var/lib/postgresql/data", True)],
               "tmpfs": ["/tmp:rw,noexec,nosuid,size=64m,uid=999,gid=999,mode=1770", "/run/postgresql:rw,noexec,nosuid,size=16m,uid=999,gid=999,mode=0770", "/run/patroni:rw,noexec,nosuid,size=16m,uid=999,gid=999,mode=0700"],
               "devices": ["/dev/watchdog:/dev/watchdog:rw"],
               "networks": {"cluster": {"ipv4_address": node["bridge"]["postgres"]}},
               "healthcheck": {"test": ["CMD", "/usr/local/bin/patroni-healthcheck"], "interval": "10s", "timeout": "5s", "retries": 3, "start_period": "120s"}})
    for filename in ("ca.crt", "patroni.crt", "patroni.key", "postgres-password", "replication-password", "rewind-password", "patroni-api-password"):
        pg["volumes"].append(_mount("./secrets/" + filename, "/run/secrets/" + filename))
    etcd = _service(images["etcd"], 65532, plan.get("etcd_memory_mb", 128), labels)
    etcd.update({"platform": "linux/" + node["architecture"], "cpus": 0.5, "extra_hosts": aliases,
                 "entrypoint": ["/usr/local/bin/etcd"], "command": ["--config-file=/config/etcd.yml"],
                 "ports": _published(node, "etcd_client", 2379) + _published(node, "etcd_peer", 2380),
                 "volumes": [_mount("./config/etcd.yml", "/config/etcd.yml"), _mount("./data/etcd", "/etcd-data", True)]
                            + [_mount("./secrets/" + filename, "/run/secrets/" + filename) for filename in ("ca.crt", "etcd.crt", "etcd.key")],
                 "networks": {"cluster": {"ipv4_address": node["bridge"]["etcd"]}},
                 "healthcheck": {"test": ["CMD", "/usr/local/bin/etcdctl", "--endpoints=https://127.0.0.1:2379", "--cacert=/run/secrets/ca.crt", "--cert=/run/secrets/etcd.crt", "--key=/run/secrets/etcd.key", "endpoint", "health"], "interval": "10s", "timeout": "5s", "retries": 3}})
    health = _service(images["haproxy"], 99, 64, labels)
    health.update({"platform": "linux/" + node["architecture"], "cpus": 0.25, "command": ["haproxy", "-W", "-db", "-f", "/config/health.cfg"],
                   "ports": _published(node, "health", 8080), "volumes": [_mount("./config/health.cfg", "/config/health.cfg")],
                   "networks": {"cluster": {"ipv4_address": node["bridge"]["health"]}},
                   "healthcheck": {"test": ["CMD", "haproxy", "-c", "-f", "/config/health.cfg"], "interval": "30s", "timeout": "5s", "retries": 3}})
    network = {"name": network_name, "driver": "bridge",
               "driver_opts": {"com.docker.network.bridge.name": bridge_name,
                               "com.docker.network.bridge.enable_icc": "false",
                               "com.docker.network.bridge.host_binding_ipv4": "127.0.0.1"},
               "ipam": {"config": [{"subnet": node["bridge"]["subnet"], "gateway": node["bridge"]["gateway"]}]},
               "labels": labels}
    compose = {"name": network_name, "services": {"postgres": pg, "etcd": etcd, "health": health},
               "networks": {"cluster": {"name": network_name, "external": True}}}
    _json(directory / "docker-compose.yml", compose)
    _json(directory / "network-spec.json", network, 0o600)
    _json(directory / "config/patroni.yml", _patroni(plan, node))
    _json(directory / "config/etcd.yml", _etcd(plan, node))
    _write(directory / "config/health.cfg", "global\n    log stdout format raw local0\n    maxconn 100\n\ndefaults\n    mode http\n    log global\n    timeout connect 3s\n    timeout client 10s\n    timeout server 10s\n\nfrontend health_only\n    bind 0.0.0.0:8080\n    acl allowed_method method GET HEAD\n    acl allowed_path path -m str /primary /replica /readiness /liveness /patroni /read-only\n    http-request deny deny_status 403 unless allowed_method allowed_path\n    http-request del-header Authorization\n    http-request del-header Proxy-Authorization\n    http-request del-header Upgrade\n    default_backend patroni_local\n\nbackend patroni_local\n    server patroni " + node["bridge"]["postgres"] + ":8008\n")
    _write(directory / ".env", f"COMPOSE_PROJECT_NAME={network_name}\nPGHOST=/run/postgresql\n", 0o600)
    owners = {"data/postgres": {"uid": 999, "gid": 999, "mode": "0700"}, "data/etcd": {"uid": 65532, "gid": 65532, "mode": "0700"}}
    for filename in ("postgres-password", "replication-password", "rewind-password", "patroni-api-password", "patroni.key"):
        owners["secrets/" + filename] = {"uid": 999, "gid": 999, "mode": "0400"}
    owners["secrets/etcd.key"] = {"uid": 65532, "gid": 65532, "mode": "0400"}
    _json(directory / "file-owners.json", owners, 0o600)
    _json(directory / ".instance.json", {"instance_id": plan["instance_id"], "node": node["name"], "bridge_name": bridge_name}, 0o600)
