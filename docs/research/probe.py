#!/usr/bin/env python3
"""Probe a SuperScalar K10 (Clouder CRS10) control board from macOS.

Read-only: discovery, status queries, FTP credential check. Writes nothing.

Usage:
  python3 probe.py discover
  python3 probe.py all <miner_ip>
  python3 probe.py status <miner_ip>
  python3 probe.py miners <miner_ip>
  python3 probe.py ftp <miner_ip>
"""

import ftplib
import json
import socket
import sys
import time

UDP_PORT = 5510
MGR_PORT = 5511
MINER_PORTS = (5512, 5513, 5514)
DISCOVER_PKT = b"are you crs10 miner?"
REPLY_MARK = b"cloudersemi"
FTP_USERS = [("clouder", "qweclouder"), ("clouder", "clouder"), ("pi", "raspberry")]


def trim_json(raw: bytes) -> str:
    """Mirror the tool's CheckJosonFormat: cut after first balanced {...}."""
    text = raw.decode("utf-8", errors="replace")
    depth = 0
    for i, ch in enumerate(text):
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[: i + 1]
    return text


def send_api(ip: str, port: int, cmd: str, timeout: float = 2.0) -> str | None:
    """One-shot TCP JSON call, same framing as Miner_Utility.SendApi."""
    try:
        with socket.create_connection((ip, port), timeout=timeout) as s:
            s.settimeout(timeout)
            s.sendall(cmd.encode("utf-8"))
            time.sleep(0.01)  # the official tool sleeps 10 ms here
            data = s.recv(1 << 20)
        return trim_json(data)
    except OSError as exc:
        print(f"  [{port}] {cmd.split('|')[0]} failed: {exc}")
        return None


def discover(timeout_s: float = 3.0) -> list[str]:
    """Broadcast discovery like UdpScanIP(); returns miner IPs."""
    found = []
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    sock.settimeout(0.5)
    try:
        sock.sendto(DISCOVER_PKT, ("255.255.255.255", UDP_PORT))
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            try:
                data, addr = sock.recvfrom(4096)
            except socket.timeout:
                continue
            if REPLY_MARK in data and addr[0] not in found:
                found.append(addr[0])
                print(f"  found miner at {addr[0]} (reply: {data[:80]!r})")
    finally:
        sock.close()
    if not found:
        print("  no miners replied (is the board powered & on this LAN?)")
    return found


def show(label: str, payload: str | None) -> None:
    if payload is None:
        return
    try:
        print(f"  {label}: {json.dumps(json.loads(payload), indent=2, ensure_ascii=False)}")
    except json.JSONDecodeError:
        print(f"  {label} (raw): {payload[:400]}")


def ftp_check(ip: str) -> None:
    for user, pw in FTP_USERS:
        try:
            ftp = ftplib.FTP()
            ftp.connect(ip, 21, timeout=5)
            ftp.login(user, pw)
            print(f"  FTP LOGIN OK: {user} / {pw}")
            print("  /app listing:")
            ftp.retrlines("LIST /app")
            ftp.quit()
            return
        except Exception as exc:  # ftplib errors + socket errors in one net
            print(f"  ftp {user}/{pw}: {exc}")
    print("  no default FTP credential worked")


def main() -> None:
    if len(sys.argv) < 2:
        print(__doc__)
        sys.exit(1)
    mode = sys.argv[1]
    if mode == "discover":
        discover()
    elif mode in {"status", "miners", "all", "ftp"} and len(sys.argv) == 3:
        ip = sys.argv[2]
        if mode in {"status", "all"}:
            print(f"getMngStatus @ {ip}:5511")
            show("manager", send_api(ip, MGR_PORT, "getMngStatus"))
        if mode in {"miners", "all"}:
            for port in MINER_PORTS:
                print(f"getMinerStatus @ {ip}:{port}")
                show(f"miner-{port}", send_api(ip, port, "getMinerStatus"))
        if mode in {"ftp", "all"}:
            ftp_check(ip)
    else:
        print(__doc__)
        sys.exit(1)


if __name__ == "__main__":
    main()
