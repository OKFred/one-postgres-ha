"""Derive alerts from one cluster snapshot. Missing evidence is never recovery."""

GIB = 1024 ** 3
MIB = 1024 ** 2


def evaluate(cfg, sample, state, now):
    events = []
    active = state.setdefault("active", {})
    candidates = {}
    rates = {}
    previous = state.get("traffic", {})
    elapsed = now - state.get("time", 0)
    # Do not count stale measurements as consecutive samples.
    pending = state.get("pending", {}) if 0 < elapsed <= 300 else {}

    def observe(key, severity, text, immediate=False):
        level = int(severity)
        old = active.get(key, {}).get("level", 0)
        if old == level:
            if level:
                active[key]["text"] = text
            return
        last = pending.get(key, {})
        count = last["count"] + 1 if last.get("level") == level else 1
        if not immediate and count < cfg["confirm_samples"]:
            candidates[key] = {"level": level, "count": count}
            return
        if level:
            active[key] = {"level": level, "text": text, "since": now}
        else:
            del active[key]
        events.append({"kind": "alert" if level else "recovery", "level": level,
                       "key": key, "text": text})

    nodes = sample.get("nodes", {})
    observe("collection", 2 if not nodes else 0,
            "集群采集失败" if not nodes else "集群采集正常")
    primaries = []
    for name, node in sorted(nodes.items()):
        up = node["up"]
        observe("node/" + name, 2 if not up else 0,
                f"{name} " + ("节点采集正常" if up else "节点或数据库不可达"))
        free = node.get("disk_free_bytes")
        if free is not None:
            low = free < cfg["disk_free_gib"] * GIB
            observe("disk/" + name, 2 if low else 0,
                    f"{name} 数据盘剩余 {free / GIB:.2f} GiB", immediate=low)
        traffic = node.get("traffic")
        if node.get("core") and up:
            observe("traffic_probe/" + name, traffic is None,
                    f"{name} 入口统计" + ("不可用" if traffic is None else "正常"))
        if traffic:
            rates[name] = dict(traffic)
            before = previous.get(name)
            if before and traffic["epoch"] == before["epoch"] and 0 < elapsed <= 300:
                delta = [traffic[k] - before[k] for k in ("in_bytes", "out_bytes")]
                if min(delta) >= 0:
                    rx, tx = (d / MIB / elapsed for d in delta)
                    rates[name].update(rx_mib_s=round(rx, 3), tx_mib_s=round(tx, 3))
                    observe("traffic/" + name, max(rx, tx) >= cfg["traffic_mib_s"],
                            f"{name} PG 入口收/发 {rx:.2f}/{tx:.2f} MiB/s")
        if up and node.get("primary") is True:
            primaries.append(name)
        if up and node.get("lag_bytes") is not None:
            lag = node["lag_bytes"] / MIB
            observe("lag/" + name, lag >= cfg["replica_lag_mib"],
                    f"{name} 复制延迟 {lag:.2f} MiB")

    # A formerly second primary going silent does not prove it has stepped down.
    if len(primaries) > 1:
        state["multiple_primaries"] = True
    elif nodes and all(node["up"] for node in nodes.values()):
        state["multiple_primaries"] = False
    if nodes and (len(primaries) != 1 or not state.get("multiple_primaries")):
        observe("primary", 0 if len(primaries) == 1 else 2,
                f"可见主库数 {len(primaries)}", immediate=len(primaries) > 1)
    if len(primaries) == 1 and not state.get("multiple_primaries"):
        leader = primaries[0]
        last = state.get("leader")
        if last and last != leader:
            events.append({"kind": "switch", "level": 1, "key": "leader",
                           "text": f"观察到主库变更 {last} → {leader}"})
        state["leader"] = leader
        primary = nodes[leader]
        if primary.get("sync_ready") is not None:
            ready = primary["sync_ready"]
            observe("sync", 0 if ready else 2,
                    "同步备库就绪" if ready else "缺少流式同步备库，提交可能阻塞")
        for db, budget in cfg["databases"].items():
            row = primary["databases"].get(db)
            observe("missing/" + db, 0 if row else 2,
                    f"{db} " + ("可见" if row else "在主库中不可见"))
            if not row:
                continue
            size = row["bytes"] / GIB
            limit = budget["storage_gib"]
            pct = size * 100 / limit
            level = sum(pct >= t for t in (80, 90, 100))
            observe("storage/" + db, level,
                    f"{db} 容量 {size:.2f}/{limit} GiB ({pct:.1f}%)", immediate=level == 3)
            used, quota = row["connections"], budget["connections"]
            observe("connections/" + db, 2 if used >= quota else int(used >= quota * .8),
                    f"{db} 数据库连接 {used}/{quota}")
            observe("locks/" + db, row["waiting"] >= cfg["lock_waiters"],
                    f"{db} 锁等待会话 {row['waiting']}")

    state.update(time=now, traffic=rates, pending=candidates)
    return events
