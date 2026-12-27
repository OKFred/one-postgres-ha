"""Controller-only PostgreSQL alerts. Run with the existing Linux tools image."""

from collections import deque
from datetime import datetime, timezone
import fcntl
import getpass
import json
import os
from pathlib import Path
import re
import stat
import sys
import tempfile
import time

import feishu
from collector import collect
from rules import evaluate

ROOT = Path(__file__).resolve().parents[2]
DIRECTORY = ROOT / ".local/alerts"
EXAMPLE = ROOT / "config/alerts.example.json"
LOG_SIZE = 2 * 1024 * 1024
LEVELS = ("恢复", "提醒", "严重", "已达上限")


def utc(now):
    return datetime.fromtimestamp(now, timezone.utc).isoformat(timespec="seconds")


def require(condition):
    if not condition:
        raise ValueError("Invalid private alert input")


def unique(pairs):
    result = dict(pairs)
    require(len(result) == len(pairs))
    return result


def validate(data):
    require(isinstance(data, dict) and data.keys() == json.loads(EXAMPLE.read_text()).keys())
    require(type(data["feishu"]) is bool and isinstance(data["label"], str)
            and re.fullmatch(r"[\w .-]{1,48}", data["label"]) and data["label"].strip())
    for name, maximum in (("confirm_samples", 10), ("lock_waiters", 100000)):
        require(type(data[name]) is int and 1 <= data[name] <= maximum)
    for name in ("disk_free_gib", "traffic_mib_s", "replica_lag_mib"):
        require(type(data[name]) in (int, float) and 0.001 <= data[name] <= 10**9)
    require(isinstance(data["databases"], dict) and len(data["databases"]) <= 256)
    for db, budget in data["databases"].items():
        require(re.fullmatch("[A-Za-z_][A-Za-z0-9_]{0,62}", db)
                and isinstance(budget, dict) and budget.keys() == {"storage_gib", "connections"}
                and type(budget["storage_gib"]) in (int, float)
                and 0.001 <= budget["storage_gib"] <= 10**9
                and type(budget["connections"]) is int and 1 <= budget["connections"] <= 100000)
    return data


def exists(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1
            and info.st_uid == os.geteuid() and not info.st_mode & 0o077)
    return True


def read(path):
    require(exists(path))
    return json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique)


def save(path, value):
    exists(path)
    fd, tmp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            json.dump(value, file, ensure_ascii=False, indent=2, allow_nan=False)
            file.write("\n")
            file.flush()
            os.fsync(file)
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


def record(directory, now, kind, **fields):
    path = directory / "events.jsonl"
    if exists(path) and path.stat().st_size >= LOG_SIZE:
        old = directory / "events.jsonl.1"
        if exists(old):
            old.replace(directory / "events.jsonl.2")
        path.replace(old)
    entry = {"time": utc(now), "kind": kind, **fields}
    with path.open("a", encoding="utf-8") as log:
        log.write(json.dumps(entry, ensure_ascii=False, separators=(",", ":")) + "\n")
        log.flush()
        os.fsync(log)


def credentials(directory):
    data = read(directory / "feishu.json")
    require(isinstance(data, dict) and data.keys() == {"webhook", "secret"})
    feishu.validate(**data)
    return data


def deliver(directory, now, label, lines):
    # Only fixed diagnostics may leave this boundary, even on a bad private file.
    try:
        account = credentials(directory)
        prefix = "[PG-HA]" if label == "PG-HA" else f"[PG-HA] {label}"
        text = f"{prefix} {utc(now)}\n" + "\n".join(lines)
        if len(text) > 4000:
            text = text[:3900] + "\n其余事件请查看控制端本地日志"
        feishu.send(**account, message=text)
    except (ValueError, OSError):
        error = "feishu_config"
    except RuntimeError as exc:
        error = str(exc) if re.fullmatch(r"feishu_[a-z_]+", str(exc)) else "feishu_error"
    else:
        record(directory, now, "sent", count=len(lines))
        return True
    record(directory, now, "delivery_failed", code=error)
    print(f"ERROR: {error}. Local events retained.", file=sys.stderr)
    return False


def cycle(directory, cfg, state, sample, now, preview=False):
    # A removed budget is not a recovery and must not keep paging the operator.
    retired = set()
    for section in ("active", "pending", "queue"):
        for key in list(state.get(section, {})):
            scope, _, name = key.partition("/")
            if scope in ("storage", "connections", "locks", "missing") and name not in cfg["databases"]:
                del state[section][key]
                retired.add(key)
    events = evaluate(cfg, sample, state, now)
    nodes = sample.get("nodes", {})
    ok = bool(nodes) and all(node["up"] for node in nodes.values())
    # Save only opted-in business metrics. Never persist raw SQL or Ansible output.
    summary = {host: {**node, "traffic": state["traffic"].get(host), "databases": {
        db: row for db, row in node["databases"].items() if db in cfg["databases"]
    }} for host, node in nodes.items()}
    report = {"time": utc(now), "nodes": summary, "events": events,
              "active": state["active"], "pending": state["pending"]}
    if preview:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return ok
    record(directory, now, "sample", nodes=summary)
    for key in sorted(retired):
        record(directory, now, "budget_removed", key=key)
    for event in events:
        record(directory, now, **event)
    if cfg["feishu"]:
        queue = state.setdefault("queue", {})
        if not state.get("notifying"):
            for key, alert in state["active"].items():
                queue[key] = {"line": f"【仍在告警】{alert['text']}", "tries": 0}
        for event in events:
            title = "切主" if event["kind"] == "switch" else LEVELS[event["level"]]
            queue[event["key"]] = {"line": f"【{title}】{event['text']}", "tries": 0}
    else:
        state.pop("queue", None)
    state["notifying"] = cfg["feishu"]
    path = directory / "state.json"
    save(path, state)
    if state.get("queue"):
        queue = state["queue"]
        if deliver(directory, now, cfg["label"], [item["line"] for item in queue.values()]):
            queue.clear()
        else:
            ok = False
            for key, item in list(queue.items()):
                item["tries"] += 1
                if item["tries"] >= 3:
                    record(directory, now, "retry_exhausted", key=key)
                    del queue[key]
        save(path, state)
    if not ok:
        print("Check local alert logs for unavailable nodes or notification failures.", file=sys.stderr)
    print(f"events={len(events)} active={len(state['active'])} queued={len(state.get('queue', {}))}")
    return ok


def execute(action, directory):
    config = directory / "config.json"
    path = directory / "state.json"
    if action == "init":
        if not exists(config):
            save(config, validate(json.loads(EXAMPLE.read_text())))
        validate(read(config))
        print("Private configuration ready: .local/alerts/config.json")
        return True
    if action == "log":
        tail = deque(maxlen=30)
        for name in ("events.jsonl.1", "events.jsonl"):
            if exists(directory / name):
                with (directory / name).open(encoding="utf-8") as source:
                    tail.extend(source)
        print("".join(tail), end="")
        return True
    state = read(path) if exists(path) else {}
    if action == "status":
        print(json.dumps({"last_sample": utc(state["time"]) if state else None,
                          "last_known_primary": state.get("leader"),
                          "active": state.get("active", {}), "queued": len(state.get("queue", {}))},
                         ensure_ascii=False, indent=2))
        return True
    cfg = validate(read(config))
    if action == "configure":
        require(sys.stdin.isatty())
        account = {"webhook": getpass.getpass("Feishu webhook (hidden): "),
                   "secret": getpass.getpass("Signing secret (hidden, empty disables signing): ") or None}
        feishu.validate(**account)
        save(directory / "feishu.json", account)
        save(config, {**cfg, "feishu": True})
        print("Feishu enabled for subsequent runs. No message sent.")
        return True
    if action == "check":
        if cfg["feishu"]:
            credentials(directory)
        print("Configuration valid. Feishu " + ("enabled" if cfg["feishu"] else "disabled"))
        return True
    if action == "test":
        require(cfg["feishu"])
        return deliver(directory, time.time(), cfg["label"], ["飞书机器人测试，无需处理"])
    require(action in ("preview", "run"))
    try:
        snapshot = collect("/inventory.yml", ROOT, cfg["databases"])
    except RuntimeError:
        snapshot = {}
        print("ERROR: cluster sample unavailable", file=sys.stderr)
    return cycle(directory, cfg, state, snapshot, time.time(), preview=action == "preview")


def main(action, directory=DIRECTORY):
    os.umask(0o077)
    fd = os.open(directory, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        require(info.st_uid == os.geteuid() and not info.st_mode & 0o077)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return 0 if execute(action, directory) else 1
    finally:
        os.close(fd)


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1]))
    except BlockingIOError:
        sys.exit("ERROR: another alert operation is running")
    except (ValueError, OSError, EOFError, KeyError, TypeError, IndexError, OverflowError, RecursionError):
        sys.exit("ERROR: check .local/alerts inputs, private permissions and available space")
