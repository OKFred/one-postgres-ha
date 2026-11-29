"""Short, non-persistent DNS egress observation for the owned Linux VM lab."""
from __future__ import annotations

import ipaddress
import json
import os
import secrets
import socket
import struct
import sys
import threading


def verify_dns_boundary(lab) -> None:
    """Require a real PG resolver failure without a host-forwarded DNS nonce."""
    if sys.platform != "linux" or os.geteuid() != 0 or not hasattr(socket, "AF_PACKET"):
        raise RuntimeError("The DNS boundary probe requires the root disposable Linux lab")
    network_name = lab.prefix + "-lan1"
    if network_name not in lab.networks:
        raise RuntimeError("The DNS positive control requires this lab's owned mock LAN")
    network = json.loads(lab.docker("network", "inspect", network_name).stdout)[0]
    label = "io.one-postgres-ha.ssh-wan"
    target = ipaddress.ip_address("172.29.151.2")
    if (network.get("Labels", {}).get(label) != lab.identity
            or not any(entry.get("Subnet") == "172.29.151.0/24"
                       for entry in (network.get("IPAM", {}).get("Config") or []))
            or not any(ipaddress.ip_interface(entry["IPv4Address"]).ip == target
                       for entry in network.get("Containers", {}).values() if entry.get("IPv4Address"))):
        raise RuntimeError("Refusing to send a DNS control outside this lab's attached mock LAN")

    container = lab.services[1, "postgres"]
    inspected = json.loads(lab.docker("inspect", container).stdout)[0]
    labels = inspected.get("Config", {}).get("Labels", {})
    host = inspected.get("HostConfig", {})
    if (labels.get(label) != lab.identity
            or labels.get("io.one-postgres-ha.node") != lab.plan["nodes"][0]["name"]
            or host.get("Dns") != ["127.0.0.1"] or host.get("DnsSearch") != ["."]):
        raise RuntimeError("The real PostgreSQL container does not have the explicit loopback-only DNS policy")

    positive = ("pgw-dns-positive-" + secrets.token_hex(12)).encode("ascii")
    negative = ("pgw-dns-negative-" + secrets.token_hex(12)).encode("ascii")
    counts = {"positive": 0, "negative": 0}
    observed = threading.Event()
    stopped = threading.Event()
    capture_failed = threading.Event()
    # An unbound packet socket observes every host interface, including loopback;
    # it does not observe a container's own loopback DNS exchange.
    capture = socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(0x0003))
    reader = None
    try:
        capture.settimeout(0.1)
        capture.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1024 * 1024)
        # Linux reports socket receive-queue overflow as ancillary uint32 data.
        # A dropped frame makes absence of the negative nonce inconclusive.
        overflow_option = getattr(socket, "SO_RXQ_OVFL", 40)
        capture.setsockopt(socket.SOL_SOCKET, overflow_option, 1)

        def collect() -> None:
            while not stopped.is_set():
                try:
                    frame, ancillary, _, _ = capture.recvmsg(65535, socket.CMSG_SPACE(4))
                except socket.timeout:
                    continue
                except OSError:
                    if not stopped.is_set():
                        capture_failed.set()
                    return
                for level, option, data in ancillary:
                    if (level == socket.SOL_SOCKET and option == overflow_option
                            and len(data) >= 4 and struct.unpack("=I", data[:4])[0]):
                        capture_failed.set()
                if positive in frame:
                    counts["positive"] += 1
                    observed.set()
                if negative in frame:
                    counts["negative"] += 1

        reader = threading.Thread(target=collect, name="pgw-dns-nonce-observer", daemon=True)
        reader.start()
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as control:
            control.sendto(positive, (str(target), 53))
        if not observed.wait(3) or capture_failed.is_set():
            raise RuntimeError("The DNS packet observer failed its owned-LAN positive control")

        code = ("import json,socket,sys\n"
                "try:socket.getaddrinfo(sys.argv[1],5432)\n"
                "except socket.gaierror:print(json.dumps({'gai_failed':True}));sys.exit(0)\n"
                "sys.exit(3)\n")
        result = lab.docker("exec", "-i", container, "python3", "-c", code,
                            negative.decode("ascii") + ".invalid", check=False, timeout=15)
        if result.returncode != 0 or json.loads(result.stdout) != {"gai_failed": True}:
            raise RuntimeError("The real PostgreSQL container did not reject external DNS resolution")
        # Drain already-queued frames before closing the observation window.
        stopped.wait(0.3)
    finally:
        stopped.set()
        capture.close()
        if reader is not None:
            reader.join(2)
            if reader.is_alive():
                raise RuntimeError("The DNS packet observer did not stop")
    if capture_failed.is_set() or counts["negative"]:
        raise RuntimeError("External DNS egress was observed or packet capture was incomplete")
    lab.note("real PostgreSQL external DNS fails without host resolver forwarding",
             explicit_loopback_dns=True, host_search_domain_removed=True, resolver_failed=True,
             positive_nonce_frames=counts["positive"], negative_nonce_frames=counts["negative"],
             capture_complete=True, packet_content_recorded=False)
