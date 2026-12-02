"""Alert engine and macOS Notification Center bridge for k10ctl."""

from __future__ import annotations

import shutil
import subprocess
import time
from dataclasses import asdict, dataclass
from typing import Any

from k10ctl.config import AlertConfig
from k10ctl.telemetry import FullStatus, MinerState


@dataclass
class Alert:
    ip: str
    severity: str  # "warning" | "critical"
    category: str  # "thermal" | "state" | "fan" | "hash_error" | "connectivity"
    message: str
    ts: float

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def send_macos_notification(title: str, message: str) -> bool:
    """Best-effort macOS Notification Center toast via `osascript`."""
    osascript = shutil.which("osascript")
    if not osascript:
        return False
    safe_title = title.replace("\\", "\\\\").replace('"', '\\"')
    safe_msg = message.replace("\\", "\\\\").replace('"', '\\"')
    script = f'display notification "{safe_msg}" with title "{safe_title}"'
    try:
        subprocess.run(
            [osascript, "-e", script],
            capture_output=True,
            timeout=3,
            check=False,
        )
        return True
    except Exception:
        return False


class AlertEngine:
    """Stateful alert evaluator with cooldown deduplication per (ip, category)."""

    def __init__(self, cfg: AlertConfig, *, cooldown_seconds: float = 300.0) -> None:
        self.cfg = cfg
        self.cooldown_seconds = cooldown_seconds
        self._non_mining_since: dict[str, float] = {}
        self._last_hash_errors: dict[str, int] = {}
        self._last_notified: dict[tuple[str, str], float] = {}
        self.active_alerts: dict[str, list[Alert]] = {}

    def evaluate(
        self,
        status: FullStatus,
        *,
        now: float | None = None,
        board_temp_limit: float | None = None,
        psu_temp_limit: float | None = None,
    ) -> list[Alert]:
        """Evaluate a status sample and return newly triggered (cooldown-filtered) alerts."""
        ts = time.time() if now is None else now
        ip = status.ip
        current: list[Alert] = []

        if not status.reachable or status.manager is None:
            current.append(
                Alert(
                    ip=ip,
                    severity="critical",
                    category="connectivity",
                    message=f"Miner {ip} unreachable: {status.error or 'connection failed'}",
                    ts=ts,
                )
            )
            self._non_mining_since.setdefault(ip, ts)
        else:
            mgr = status.manager
            b_limit = board_temp_limit if board_temp_limit is not None else self.cfg.board_temp_max
            p_limit = psu_temp_limit if psu_temp_limit is not None else self.cfg.psu_temp_max

            # 1. Thermal limits
            if mgr.max_board_temp is not None and mgr.max_board_temp > b_limit:
                current.append(
                    Alert(
                        ip=ip,
                        severity="critical",
                        category="thermal",
                        message=f"Board temp {mgr.max_board_temp:.1f} C exceeds limit {b_limit:.1f} C",
                        ts=ts,
                    )
                )
            if mgr.max_psu_temp is not None and mgr.max_psu_temp > p_limit:
                current.append(
                    Alert(
                        ip=ip,
                        severity="critical",
                        category="thermal",
                        message=f"PSU temp {mgr.max_psu_temp:.1f} C exceeds limit {p_limit:.1f} C",
                        ts=ts,
                    )
                )
            if mgr.max_chip_temp is not None and mgr.max_chip_temp > self.cfg.chip_temp_max:
                current.append(
                    Alert(
                        ip=ip,
                        severity="critical",
                        category="thermal",
                        message=f"Chip temp {mgr.max_chip_temp:.1f} C exceeds limit {self.cfg.chip_temp_max:.1f} C",
                        ts=ts,
                    )
                )

            # 2. State != mining > N minutes
            if mgr.state == MinerState.MINING:
                self._non_mining_since.pop(ip, None)
            else:
                since = self._non_mining_since.setdefault(ip, ts)
                elapsed_min = (ts - since) / 60.0
                if elapsed_min >= self.cfg.non_mining_minutes:
                    current.append(
                        Alert(
                            ip=ip,
                            severity="warning",
                            category="state",
                            message=(
                                f"State is {mgr.state.value!r} (not mining) for "
                                f"{elapsed_min:.0f} min (threshold {self.cfg.non_mining_minutes} min)"
                            ),
                            ts=ts,
                        )
                    )

            # 3. Fan RPM anomaly (only critical if mining or fan alarm present)
            fan_alarm = any("风扇" in e or "fan" in e.lower() for e in mgr.errors)
            if mgr.state == MinerState.MINING and mgr.fans:
                for idx, rpm in enumerate(mgr.fans, start=1):
                    if rpm < self.cfg.fan_rpm_min or rpm > self.cfg.fan_rpm_max:
                        current.append(
                            Alert(
                                ip=ip,
                                severity="critical",
                                category="fan",
                                message=(
                                    f"Fan {idx} RPM {rpm} outside normal range "
                                    f"({self.cfg.fan_rpm_min}..{self.cfg.fan_rpm_max})"
                                ),
                                ts=ts,
                            )
                        )
            elif fan_alarm:
                current.append(
                    Alert(
                        ip=ip,
                        severity="warning",
                        category="fan",
                        message=f"Fan telemetry alarm reported (RPMs={mgr.fans})",
                        ts=ts,
                    )
                )

            # 4. Hash-error burst
            prev_err = self._last_hash_errors.get(ip)
            self._last_hash_errors[ip] = mgr.hash_error
            if prev_err is not None:
                delta = mgr.hash_error - prev_err
                if delta >= self.cfg.hash_error_burst:
                    current.append(
                        Alert(
                            ip=ip,
                            severity="warning",
                            category="hash_error",
                            message=(
                                f"Hash-error burst: +{delta} errors since last sample "
                                f"(total {mgr.hash_error})"
                            ),
                            ts=ts,
                        )
                    )

        self.active_alerts[ip] = current

        newly_triggered: list[Alert] = []
        for alert in current:
            key = (alert.ip, alert.category)
            last = self._last_notified.get(key, 0.0)
            if (ts - last) >= self.cooldown_seconds:
                self._last_notified[key] = ts
                newly_triggered.append(alert)
                if self.cfg.macos_notify:
                    send_macos_notification(
                        f"k10ctl [{alert.severity.upper()}] {alert.ip}",
                        alert.message,
                    )
        return newly_triggered
