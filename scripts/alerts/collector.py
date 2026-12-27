"""One fresh, bounded Ansible sample. No credentials or command logs in results."""

import json
import os
from pathlib import Path
import re
import subprocess
import tempfile


def counter(value):
    return value if type(value) is int and 0 <= value < 2**64 else None


def metrics(values, fields):
    if isinstance(values, dict) and all(counter(values.get(k)) is not None for k in fields):
        return {k: values[k] for k in fields}
    return None


def normalize(raw):
    if not isinstance(raw, dict) or not raw:
        raise ValueError
    nodes, positions = {}, {}
    for host, record in raw.items():
        if (not re.fullmatch("[a-z][a-z0-9-]{1,48}", host)
                or not isinstance(record, dict) or type(record.get("core")) is not bool):
            raise ValueError
        node = nodes[host] = {
            "core": record["core"], "up": False, "disk_free_bytes": None, "primary": None,
            "sync_ready": None, "lag_bytes": None, "traffic": None, "databases": {},
        }
        try:
            sample = json.loads(record["probe"])
        except (ValueError, TypeError, KeyError):
            continue
        if not isinstance(sample, dict):
            continue
        node["disk_free_bytes"] = counter(sample.get("disk_free_bytes"))
        traffic = sample.get("traffic")
        counts = metrics(traffic, ("in_bytes", "out_bytes"))
        if (node["core"] and counts and isinstance(traffic.get("epoch"), str)
                and re.fullmatch(r"[0-9]{1,20}:[0-9]{1,20}", traffic["epoch"])):
            node["traffic"] = {**counts, "epoch": traffic["epoch"]}
        sql = sample.get("sql")
        if not isinstance(sql, dict) or type(sql.get("primary")) is not bool:
            continue
        node.update(up=True, primary=sql["primary"])
        if node["primary"] and type(sql.get("sync_ready")) is bool:
            node["sync_ready"] = sql["sync_ready"]
        system, lsn = sql.get("system_id"), counter(sql.get("lsn"))
        if isinstance(system, str) and re.fullmatch("[0-9]{1,20}", system) and lsn is not None:
            positions[host] = (system, lsn)
        if isinstance(sql.get("databases"), dict):
            for db, values in sql["databases"].items():
                fields = metrics(values, ("bytes", "connections", "waiting"))
                if fields and re.fullmatch("[A-Za-z_][A-Za-z0-9_]{0,62}", db):
                    node["databases"][db] = fields

    primaries = [host for host, node in nodes.items() if node["primary"]]
    if len(primaries) == 1 and primaries[0] in positions:
        system, current = positions[primaries[0]]
        for host, (identity, lsn) in positions.items():
            if identity == system:
                nodes[host]["lag_bytes"] = max(0, current - lsn)
    return {"nodes": nodes}


def collect(inventory: str, root: Path, databases=()) -> dict:
    try:
        with tempfile.TemporaryDirectory(prefix="ha-alerts-") as directory:
            sample = Path(directory) / "sample.json"
            subprocess.run(
                ["ansible-playbook", "-i", inventory, "ansible/alerts.yml", "--timeout", "6",
                 "-e", f"private_dir={root}/.local"],
                env={**os.environ, "HA_ALERT_SAMPLE": str(sample), "HA_ALERT_DBS": ",".join(databases),
                     "ANSIBLE_CONFIG": str(root / "ansible/ansible.cfg")},
                cwd=root, check=True, timeout=60, stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            return normalize(json.loads(sample.read_text(encoding="utf-8")))
    except (OSError, ValueError, TypeError, RecursionError, subprocess.SubprocessError):
        raise RuntimeError("Cluster alert collection failed") from None
