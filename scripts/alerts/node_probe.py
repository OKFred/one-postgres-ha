"""Read-only Linux member probe sent on stdin. Never print command diagnostics."""

import csv
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys


SQL = """
WITH clients AS (
  SELECT datid, count(*) AS connections,
         count(*) FILTER (WHERE wait_event_type = 'Lock') AS waiting
  FROM pg_stat_activity
  WHERE backend_type = 'client backend' AND pid <> pg_backend_pid()
  GROUP BY datid
)
SELECT json_build_object(
  'system_id', (SELECT system_identifier::text FROM pg_control_system()),
  'primary', NOT pg_is_in_recovery(),
  'sync_ready', CASE WHEN NOT pg_is_in_recovery() THEN EXISTS (
    SELECT 1 FROM pg_stat_replication WHERE state = 'streaming' AND sync_state = 'sync'
  ) END,
  'lsn', pg_wal_lsn_diff(CASE WHEN pg_is_in_recovery() THEN pg_last_wal_replay_lsn()
                             ELSE pg_current_wal_lsn() END, '0/0'),
  'databases', COALESCE((
    SELECT json_object_agg(d.datname, json_build_object(
      'bytes', pg_database_size(d.oid),
      'connections', COALESCE(c.connections, 0), 'waiting', COALESCE(c.waiting, 0)))
    FROM pg_database d LEFT JOIN clients c ON c.datid = d.oid
    WHERE NOT pg_is_in_recovery() AND d.datallowconn AND NOT d.datistemplate
      AND d.datname::text = ANY(string_to_array(current_setting('ha_alerts.databases', true), ','))
  ), '{}'::json)
);
"""
COMPOSE = ["docker", "compose", "--env-file", ".env"]
ERRORS = (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError, csv.Error)


def run(cwd, args, timeout=3):
    return subprocess.run(
        args, cwd=cwd, timeout=timeout, check=True, text=True,
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
    ).stdout.strip()


def container_root(deploy, service):
    container = run(deploy, [*COMPOSE, "ps", "-q", service])
    if not re.fullmatch("[0-9a-f]{12,64}", container):
        raise ValueError
    pid = int(run(deploy, ["docker", "inspect", "--format", "{{.State.Pid}}", container]))
    if pid <= 0:
        raise ValueError
    return Path("/proc") / str(pid) / "root"


def free_space(deploy, mount, data, cluster):
    if not re.fullmatch("[a-z][a-z0-9-]{2,48}", cluster) or mount not in data.parents:
        raise ValueError
    pgdata = data / "postgres"
    for path in (deploy, mount, data, pgdata):
        if path == Path("/") or not path.is_dir() or path.resolve(strict=True) != path:
            raise ValueError
    disks = json.loads(run(deploy, ["findmnt", "--json", "--mountpoint", str(mount)]))["filesystems"]
    if (len(disks) != 1 or disks[0]["target"] != str(mount)
            or not disks[0]["source"].startswith("/dev/")
            or disks[0]["fstype"] not in ("ext4", "xfs", "btrfs")
            or pgdata.stat().st_dev != mount.stat().st_dev):
        raise ValueError
    for path, expected in ((deploy / ".one-postgres-ha-cluster", cluster),
                           (data / ".one-postgres-ha-cluster", cluster),
                           (pgdata / "PG_VERSION", "17")):
        if (path.is_symlink() or not path.is_file() or path.stat().st_size > 64
                or path.read_text().strip() != expected):
            raise ValueError
    space = os.statvfs(pgdata)
    return space.f_bavail * space.f_frsize


def options(names):
    if names and not all(re.fullmatch("[A-Za-z_][A-Za-z0-9_]{0,62}", db) for db in names.split(",")):
        raise ValueError
    return ("-c default_transaction_read_only=on -c statement_timeout=5000 "
            "-c lock_timeout=1000 -c search_path=pg_catalog -c role=pg_monitor "
            f"-c ha_alerts.databases={names}")


def database(deploy, data, names=""):
    mounted = container_root(deploy, "postgres") / "var/lib/postgresql/data"
    if not mounted.samefile(data / "postgres"):
        raise ValueError
    return json.loads(run(deploy, [
        *COMPOSE, "exec", "-T", "-e", "PGCONNECT_TIMEOUT=3", "-e", "PGAPPNAME=ha-alerts",
        "-e", "PGOPTIONS=" + options(names),
        "postgres", "/usr/local/bin/pg-admin", "psql", "-X", "-w", "-At",
        "-v", "ON_ERROR_STOP=1", "-d", "postgres", "-c", SQL,
    ], timeout=10))


def traffic(deploy):
    path = container_root(deploy, "haproxy") / "run/haproxy/admin.sock"
    stamp = path.stat()
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(2)
        sock.connect(str(path))
        sock.sendall(b"show stat\n")
        with sock.makefile("rb") as stream:
            rows = stream.read(1024 * 1024).decode().lstrip("# ").splitlines()
    for row in csv.DictReader(rows):
        if row["pxname"] == "postgres_write" and row["svname"] == "FRONTEND":
            return {"in_bytes": int(row["bin"]), "out_bytes": int(row["bout"]),
                    "epoch": f"{stamp.st_ino}:{stamp.st_ctime_ns}"}
    return None


def probe(deployment_root, data_mount, data_root, cluster, role, names=""):
    deploy, mount, data = map(Path, (deployment_root, data_mount, data_root))
    result = {}
    try:
        result["disk_free_bytes"] = free_space(deploy, mount, data, cluster)
    except ERRORS:
        return result
    try:
        result["sql"] = database(deploy, data, names)
    except ERRORS:
        pass
    if role == "core":
        try:
            result["traffic"] = traffic(deploy)
        except ERRORS:
            pass
    return result


if __name__ == "__main__":
    print(json.dumps(probe(*sys.argv[1:])))
