"""Discovery for SuperScalar K10 / Clouder CRS10 miners.

Supports two complementary methods:
  1. UDP 5510 broadcast (`are you crs10 miner?` -> reply contains `cloudersemi`),
     sent to both `255.255.255.255` and directed `<subnet>.255` addresses so
     VPN / routed subnets still have a shot.
  2. Concurrent TCP 5511 sweep across CIDR subnets (e.g. `192.168.1.0/24`) as
     a fast fallback when UDP broadcast does not cross VPN/L3 boundaries.
"""

from __future__ import annotations

import ipaddress
import socket
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass

from k10ctl.aes import aes_decrypt, aes_encrypt
from k10ctl.config import ApiConfig, ScanConfig
from k10ctl.protocol import K10Client, ProtocolError
from k10ctl.telemetry import parse_manager_telemetry

DISCOVER_PACKET = b"are you crs10 miner?"
REPLY_MARKER = "cloudersemi"


@dataclass
class DiscoveredMiner:
    ip: str
    method: str  # "udp" or "tcp-sweep"
    version: str = ""
    manager_ver: str = ""
    s10_type: int | None = None
    algo: str = ""
    process: str = ""
    remark: str = ""
    system_uptime: int = 0
    fans: list[int] | None = None
    udp_reply: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


def _directed_broadcasts(subnets: list[str]) -> list[str]:
    targets = ["255.255.255.255"]
    for cidr in subnets:
        try:
            net = ipaddress.ip_network(cidr, strict=False)
            if isinstance(net, ipaddress.IPv4Network):
                bcast = str(net.broadcast_address)
                if bcast not in targets:
                    targets.append(bcast)
        except ValueError:
            continue
    return targets


def udp_discover(
    *,
    udp_port: int = 5510,
    subnets: list[str] | None = None,
    timeout: float = 1.5,
    api_password: str = "",
) -> dict[str, str]:
    """Broadcast CRS10 discovery packet; returns mapping of `{ip: reply_text}`."""
    found: dict[str, str] = {}
    targets = _directed_broadcasts(subnets or [])
    payload = (
        aes_encrypt(DISCOVER_PACKET.decode("ascii"), api_password)
        if api_password
        else DISCOVER_PACKET
    )

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.settimeout(0.25)
    try:
        # Try binding to 5510 (some miners reply to source port, others to 5510); fall back to ephemeral.
        try:
            sock.bind(("0.0.0.0", udp_port))
        except OSError:
            sock.bind(("0.0.0.0", 0))

        for target in targets:
            try:
                sock.sendto(payload, (target, udp_port))
            except OSError:
                continue

        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                data, addr = sock.recvfrom(4096)
            except socket.timeout:
                continue
            except OSError:
                break
            text = (
                aes_decrypt(data, api_password)
                if api_password
                else data.decode("utf-8", errors="replace")
            )
            if REPLY_MARKER in text.lower() and addr[0] not in found:
                found[addr[0]] = text.strip("\x00 \r\n")
    finally:
        sock.close()
    return found


def _probe_tcp_host(
    ip: str,
    manager_port: int,
    tcp_timeout: float,
    api_timeout: float,
    api_password: str,
) -> DiscoveredMiner | None:
    # Fast TCP connect check first
    try:
        with socket.create_connection((ip, manager_port), timeout=tcp_timeout):
            pass
    except OSError:
        return None
    # Verify it speaks CRS10 manager JSON API
    client = K10Client(
        ip,
        manager_port=manager_port,
        timeout=api_timeout,
        api_password=api_password,
    )
    try:
        raw = client.get_mng_status()
    except ProtocolError:
        return None
    mgr = parse_manager_telemetry(raw)
    return DiscoveredMiner(
        ip=ip,
        method="tcp-sweep",
        version=mgr.version,
        manager_ver=mgr.manager_ver,
        s10_type=mgr.s10_type,
        algo=mgr.algo,
        process=mgr.process,
        remark=mgr.remark,
        system_uptime=mgr.system_uptime,
        fans=mgr.fans,
    )


def tcp_sweep(
    subnets: list[str],
    *,
    manager_port: int = 5511,
    tcp_timeout: float = 0.35,
    api_timeout: float = 2.0,
    workers: int = 64,
    api_password: str = "",
    exclude_ips: set[str] | None = None,
) -> list[DiscoveredMiner]:
    """Sweep port 5511 across all hosts in given IPv4 CIDR subnets."""
    skip = exclude_ips or set()
    hosts: list[str] = []
    for cidr in subnets:
        net = ipaddress.ip_network(cidr, strict=False)
        if not isinstance(net, ipaddress.IPv4Network):
            continue
        if net.prefixlen == 32:
            ip_str = str(net.network_address)
            if ip_str not in skip:
                hosts.append(ip_str)
        else:
            for host in net.hosts():
                ip_str = str(host)
                if ip_str not in skip:
                    hosts.append(ip_str)

    if not hosts:
        return []

    found: list[DiscoveredMiner] = []
    with ThreadPoolExecutor(max_workers=min(workers, len(hosts))) as pool:
        futures = {
            pool.submit(
                _probe_tcp_host,
                ip,
                manager_port,
                tcp_timeout,
                api_timeout,
                api_password,
            ): ip
            for ip in hosts
        }
        for fut in as_completed(futures):
            result = fut.result()
            if result is not None:
                found.append(result)
    found.sort(key=lambda m: ipaddress.ip_address(m.ip))
    return found


def scan_miners(
    *,
    api_cfg: ApiConfig,
    scan_cfg: ScanConfig,
    subnets: list[str] | None = None,
    use_broadcast: bool = True,
    use_sweep: bool = True,
    sweep_only_if_empty: bool = False,
) -> list[DiscoveredMiner]:
    """Discover miners via UDP broadcast and/or TCP 5511 sweep, enriched with telemetry."""
    target_subnets = subnets if subnets is not None else scan_cfg.subnets
    discovered: dict[str, DiscoveredMiner] = {}

    if use_broadcast:
        udp_hits = udp_discover(
            udp_port=api_cfg.udp_port,
            subnets=target_subnets,
            timeout=scan_cfg.broadcast_timeout,
            api_password=api_cfg.password,
        )
        for ip, reply in udp_hits.items():
            client = K10Client(
                ip,
                manager_port=api_cfg.manager_port,
                timeout=api_cfg.timeout,
                api_password=api_cfg.password,
            )
            entry = DiscoveredMiner(ip=ip, method="udp", udp_reply=reply)
            try:
                mgr = parse_manager_telemetry(client.get_mng_status())
                entry.version = mgr.version
                entry.manager_ver = mgr.manager_ver
                entry.s10_type = mgr.s10_type
                entry.algo = mgr.algo
                entry.process = mgr.process
                entry.remark = mgr.remark
                entry.system_uptime = mgr.system_uptime
                entry.fans = mgr.fans
            except ProtocolError:
                pass
            discovered[ip] = entry

    if use_sweep and (not sweep_only_if_empty or not discovered):
        sweep_hits = tcp_sweep(
            target_subnets,
            manager_port=api_cfg.manager_port,
            tcp_timeout=scan_cfg.tcp_timeout,
            api_timeout=api_cfg.timeout,
            workers=scan_cfg.workers,
            api_password=api_cfg.password,
            exclude_ips=set(discovered.keys()),
        )
        for hit in sweep_hits:
            discovered[hit.ip] = hit

    return sorted(discovered.values(), key=lambda m: ipaddress.ip_address(m.ip))
