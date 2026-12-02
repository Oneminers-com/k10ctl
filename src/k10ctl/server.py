"""Local web dashboard server (`k10ctl serve`) + background poller + Prometheus `/metrics`.

Pure Python stdlib (`http.server.ThreadingHTTPServer` + `threading` + `sqlite3`).
Designed for unattended 24h+ operation:
  - Polls configured miners passively on a fixed interval
  - Never sends writes automatically (all mutations require explicit POST + state guard)
  - Supports Pool/Wallet/Password config, Hardware Tuning, Control Board Firmware Upload/Rollback,
    and Hashboard Algorithm Image (.img) Upload/Burn with live non-blocking job progress
  - Stores telemetry & state transitions in SQLite with automatic 30-day pruning
  - Exposes JSON REST API, single-page HTML dashboard, and Prometheus `/metrics`
"""

from __future__ import annotations

import json
import posixpath
import shlex
import shutil
import signal
import subprocess
import threading
import time
import urllib.parse
import uuid
from dataclasses import asdict, dataclass, field
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from k10ctl import __version__
from k10ctl.alerts import AlertEngine
from k10ctl.backup import create_backup, list_backups
from k10ctl.burn import (
    BurnError,
    burn_algorithm_image,
    burn_remote_image,
    list_remote_images,
)
from k10ctl.config import AppConfig, ConfigError
from k10ctl.configs import (
    GlobalCsv,
    PoolEntry,
    SetConfigCsv,
    ValidationError,
    limits_to_dict,
    merge_algo_limits,
    parse_freq_uplimit_csv,
    validate_pool_entry,
)
from k10ctl.db import TelemetryStore
from k10ctl.discovery import scan_miners
from k10ctl.firmware import (
    FirmwareError,
    list_remote_firmwares,
    rollback_firmware,
    upload_firmware,
)
from k10ctl.ftp_client import FtpError, K10FtpClient
from k10ctl.protocol import K10Client, ProtocolError
from k10ctl.safety import (
    check_write_state,
    validate_board_temp_limit,
    validate_current_limit,
    validate_fan_rpm,
    validate_frequency,
    validate_psu_temp_limit,
    validate_target_temp,
    validate_voltage,
)
from k10ctl.telemetry import FullStatus, MinerState, _to_int_list, collect_full_status

WEB_INDEX_PATH = Path(__file__).parent / "web" / "index.html"
REPO_ROOT = Path(__file__).resolve().parents[2]

RANGE_TO_SECONDS = {
    "15m": (900, 15),
    "1h": (3600, 60),
    "6h": (21600, 60),
    "24h": (86400, 60),
    "7d": (7 * 86400, 300),
    "30d": (30 * 86400, 900),
}


def _strip_password_flag(args_str: str) -> str:
    """Remove any existing `-p <val>` tokens so we can inject the user's password cleanly."""
    try:
        tokens = shlex.split(args_str)
    except ValueError:
        tokens = args_str.split()
    out: list[str] = []
    i = 0
    while i < len(tokens):
        if tokens[i] == "-p" and i + 1 < len(tokens):
            i += 2
        else:
            out.append(tokens[i])
            i += 1
    return " ".join(out)


def discover_local_assets(cfg: AppConfig) -> dict[str, Any]:
    """Auto-discover local control-board firmware folders and hashboard `.img` files."""
    search_fw: list[Path] = []
    search_img: list[Path] = []

    for p in cfg.paths.firmware_dirs:
        search_fw.append(Path(p).expanduser())
    for p in cfg.paths.image_dirs:
        search_img.append(Path(p).expanduser())

    # Helpful default search locations (read-only scan, bounded depth)
    defaults = [
        cfg.config_path.parent / "firmware",
        cfg.config_path.parent / "images",
        REPO_ROOT.parent / "downloads",
        Path.cwd() / "downloads",
    ]
    for d in defaults:
        if d.is_dir():
            search_fw.append(d)
            search_img.append(d)

    seen_fw: set[Path] = set()
    firmwares: list[dict[str, Any]] = []
    for base in search_fw:
        if not base.is_dir():
            continue
        try:
            for mgr_file in base.rglob("manager"):
                if not mgr_file.is_file():
                    continue
                fw_dir = mgr_file.parent.resolve()
                if fw_dir in seen_fw or not (fw_dir / "miner").is_file():
                    continue
                seen_fw.add(fw_dir)
                files = [f for f in fw_dir.iterdir() if f.is_file() and not f.name.startswith(".")]
                total_bytes = sum(f.stat().st_size for f in files)
                firmwares.append(
                    {
                        "name": fw_dir.name,
                        "path": str(fw_dir),
                        "file_count": len(files),
                        "size_mb": round(total_bytes / (1024 * 1024), 2),
                    }
                )
        except OSError:
            continue

    seen_img: set[Path] = set()
    images: list[dict[str, Any]] = []
    for base in search_img:
        if not base.is_dir():
            continue
        try:
            for img_file in base.rglob("*.img"):
                if not img_file.is_file():
                    continue
                resolved = img_file.resolve()
                if resolved in seen_img:
                    continue
                size_bytes = resolved.stat().st_size
                # Hashboard algorithm bitstreams are >10 MB (exclude small 3.5 MB ff*.img board loaders)
                if size_bytes < 10 * 1024 * 1024:
                    continue
                seen_img.add(resolved)
                images.append(
                    {
                        "name": resolved.name,
                        "label": f"{resolved.parent.name}/{resolved.name}",
                        "path": str(resolved),
                        "size_bytes": size_bytes,
                        "size_mb": round(size_bytes / (1024 * 1024), 2),
                    }
                )
        except OSError:
            continue

    firmwares.sort(key=lambda x: x["name"])
    images.sort(key=lambda x: x["label"])
    return {"firmwares": firmwares, "images": images}


def native_macos_browse(kind: str) -> str | None:
    """Open a native macOS Finder dialog (`folder` or `image`) via osascript."""
    osascript = shutil.which("osascript")
    if not osascript:
        raise RuntimeError("Native browse requires macOS `osascript`.")
    if kind == "folder":
        script = 'POSIX path of (choose folder with prompt "Select K10 Control Board Firmware Folder")'
    elif kind == "image":
        script = 'POSIX path of (choose file with prompt "Select K10 Hashboard Algorithm Image (.img)" of type {"img"})'
    else:
        raise ValueError(f"Unknown browse kind: {kind!r}")
    proc = subprocess.run([osascript, "-e", script], capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        # User clicked Cancel (-128)
        if "User canceled" in proc.stderr or "-128" in proc.stderr:
            return None
        raise RuntimeError(proc.stderr.strip() or "Finder picker failed")
    return proc.stdout.strip().rstrip("/") if kind == "folder" else proc.stdout.strip()


@dataclass
class JobState:
    id: str
    kind: str  # "firmware_upload" | "image_burn"
    ip: str
    status: str = "running"  # "running" | "done" | "error"
    phase: str = "starting"
    percent: float = 0.0
    message: str = ""
    started_at: float = field(default_factory=time.time)
    finished_at: float | None = None
    logs: list[str] = field(default_factory=list)
    result: dict[str, Any] | None = None
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["elapsed_seconds"] = round((self.finished_at or time.time()) - self.started_at, 1)
        return d


class JobManager:
    """Tracks non-blocking background firmware upload & hashboard burn jobs."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._jobs: dict[str, JobState] = {}

    def create(self, kind: str, ip: str, message: str = "") -> JobState:
        jid = uuid.uuid4().hex[:10]
        job = JobState(id=jid, kind=kind, ip=ip, message=message)
        with self._lock:
            self._jobs[jid] = job
            # Keep last 50 jobs in memory
            if len(self._jobs) > 50:
                oldest = sorted(self._jobs.values(), key=lambda j: j.started_at)[0]
                if oldest.status != "running":
                    self._jobs.pop(oldest.id, None)
        return job

    def update(
        self,
        jid: str,
        *,
        status: str | None = None,
        phase: str | None = None,
        percent: float | None = None,
        message: str | None = None,
        log: str | None = None,
        result: dict[str, Any] | None = None,
        error: str | None = None,
    ) -> None:
        with self._lock:
            job = self._jobs.get(jid)
            if not job:
                return
            if status is not None:
                job.status = status
                if status in ("done", "error"):
                    job.finished_at = time.time()
            if phase is not None:
                job.phase = phase
            if percent is not None:
                job.percent = round(max(0.0, min(100.0, percent)), 1)
            if message is not None:
                job.message = message
            if log:
                stamp = time.strftime("%H:%M:%S")
                job.logs.append(f"[{stamp}] {log}")
                if len(job.logs) > 200:
                    job.logs = job.logs[-200:]
            if result is not None:
                job.result = result
            if error is not None:
                job.error = error

    def get(self, jid: str) -> dict[str, Any] | None:
        with self._lock:
            job = self._jobs.get(jid)
            return job.to_dict() if job else None

    def list_all(self, ip: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            items = [j.to_dict() for j in self._jobs.values() if ip is None or j.ip == ip]
        items.sort(key=lambda x: x["started_at"], reverse=True)
        return items

    def has_running_for_ip(self, ip: str) -> bool:
        with self._lock:
            return any(j.ip == ip and j.status == "running" for j in self._jobs.values())


class DashboardRuntime:
    """Shared state and background poller for the k10ctl web dashboard."""

    def __init__(
        self,
        cfg: AppConfig,
        *,
        miners: list[str] | None = None,
        poll_interval: int | None = None,
        db_path: Path | str | None = None,
    ) -> None:
        self.cfg = cfg
        self.poll_interval = max(2, poll_interval or cfg.dashboard.poll_interval_seconds)
        self.store = TelemetryStore(
            db_path or cfg.db_path,
            retention_days=cfg.dashboard.retention_days,
        )
        self.alerts = AlertEngine(cfg.alerts)
        self.jobs = JobManager()
        self._lock = threading.RLock()
        self._miners: list[str] = []
        for ip in (miners if miners is not None else cfg.dashboard.miners):
            clean = ip.strip()
            if clean and clean not in self._miners:
                self._miners.append(clean)
        self._latest: dict[str, FullStatus] = {}
        self._led_states: dict[str, bool] = {}
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self.started_at = time.time()
        self.poll_cycles = 0
        self.poll_errors = 0
        self._last_prune = 0.0

    def list_miners(self) -> list[str]:
        with self._lock:
            return list(self._miners)

    def add_miner(self, ip: str) -> bool:
        clean = ip.strip()
        if not clean:
            return False
        with self._lock:
            if clean not in self._miners:
                self._miners.append(clean)
                return True
        return False

    def remove_miner(self, ip: str) -> bool:
        with self._lock:
            if ip in self._miners:
                self._miners.remove(ip)
                self._latest.pop(ip, None)
                return True
        return False

    def _client_for(self, ip: str) -> K10Client:
        return K10Client(
            ip,
            manager_port=self.cfg.api.manager_port,
            miner_ports=self.cfg.api.miner_ports,
            timeout=self.cfg.api.timeout,
            api_password=self.cfg.api.password,
        )

    def poll_one(self, ip: str) -> FullStatus:
        client = self._client_for(ip)
        status = collect_full_status(
            client,
            include_miners=True,
            include_freqs=True,
            include_progress=True,
        )
        now = time.time()
        self.store.record_status(status, ts=now)
        triggered = self.alerts.evaluate(status, now=now)
        for alert in triggered:
            self.store.record_event(alert.ip, alert.severity, alert.category, alert.message, ts=now)
        with self._lock:
            self._latest[ip] = status
        return status

    def poll_once(self) -> None:
        ips = self.list_miners()
        for ip in ips:
            if self._stop_event.is_set():
                break
            try:
                self.poll_one(ip)
            except Exception as exc:
                self.poll_errors += 1
                self.store.record_event(ip, "warning", "poller", f"Poll exception: {exc}")
        self.poll_cycles += 1
        now = time.time()
        if (now - self._last_prune) >= 3600:
            try:
                self.store.prune_old(now=now)
                self._last_prune = now
            except Exception:
                pass

    def _poll_loop(self) -> None:
        while not self._stop_event.is_set():
            t0 = time.monotonic()
            self.poll_once()
            elapsed = time.monotonic() - t0
            wait_s = max(0.5, self.poll_interval - elapsed)
            self._stop_event.wait(wait_s)

    def start_poller(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._poll_loop, name="k10ctl-poller", daemon=True)
        self._thread.start()

    def stop_poller(self) -> None:
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=5.0)
        self.store.close()

    def get_overview(self) -> dict[str, Any]:
        items: list[dict[str, Any]] = []
        with self._lock:
            ips = list(self._miners)
            latest_map = dict(self._latest)
            led_map = dict(self._led_states)
        for ip in ips:
            st = latest_map.get(ip)
            snap = st.to_dict() if st else self.store.get_latest_snapshot(ip)
            alerts = [a.to_dict() for a in self.alerts.active_alerts.get(ip, [])]
            items.append(
                {
                    "ip": ip,
                    "status": snap,
                    "alerts": alerts,
                    "led_on": led_map.get(ip, False),
                }
            )
        return {
            "version": __version__,
            "uptime_seconds": round(time.time() - self.started_at, 1),
            "poll_interval_seconds": self.poll_interval,
            "poll_cycles": self.poll_cycles,
            "poll_errors": self.poll_errors,
            "algos": self.cfg.algos,
            "pool_params": self.cfg.pool_params,
            "miners": items,
        }

    def get_health(self) -> dict[str, Any]:
        return {
            "ok": True,
            "version": __version__,
            "uptime_seconds": round(time.time() - self.started_at, 1),
            "poll_cycles": self.poll_cycles,
            "poll_errors": self.poll_errors,
            "tracked_miners": self.list_miners(),
            "db": self.store.get_stats(),
        }

    # ---- Pool & Hardware Config ----

    def get_miner_pool(self, ip: str) -> dict[str, Any]:
        with K10FtpClient(ip, self.cfg.ftp) as ftp:
            cur_fw = ftp.read_current_firmware_dir()
            raw_csv = ftp.read_text(posixpath.join(cur_fw, "global.csv"))
            dev_limits = {}
            try:
                dev_limits = parse_freq_uplimit_csv(
                    ftp.read_text(posixpath.join(cur_fw, "freq_uplimit.csv"))
                )
            except FtpError:
                pass
        gcsv = GlobalCsv.parse(raw_csv)
        merged_limits = merge_algo_limits(self.cfg.algo_limits, dev_limits)
        algos = sorted(set(self.cfg.algos) | set(merged_limits.keys()))
        return {
            "ip": ip,
            "firmware_dir": cur_fw,
            **gcsv.to_dict(),
            "available_algos": algos,
            "pool_params": self.cfg.pool_params,
        }

    def set_miner_pool(self, ip: str, payload: dict[str, Any]) -> dict[str, Any]:
        algo = str(payload.get("algo", "")).strip().lower()
        if not algo:
            raise ValidationError("Algorithm is required.")
        pools_raw = payload.get("pools") or []
        if not isinstance(pools_raw, list) or not pools_raw:
            raise ValidationError("At least Pool 1 (url + user) is required.")

        profile = str(payload.get("param", "default") or "default").strip()
        extra_override = str(payload.get("extra_args", "") or "").strip()
        via_ftp = bool(payload.get("via_ftp", False))
        dry_run = bool(payload.get("dry_run", True))

        base_default = self.cfg.pool_params.get(
            "default", "-p x --dev-debug --hash-error-period 600 --hash-error-max 30"
        )
        if extra_override:
            base_extra = extra_override
        elif profile != "default" and profile in self.cfg.pool_params:
            base_extra = f"{self.cfg.pool_params[profile]} {base_default}".strip()
        else:
            base_extra = base_default

        warnings: list[str] = []
        entries: list[PoolEntry] = []
        for idx, item in enumerate(pools_raw[:3]):
            url = str(item.get("url", "")).strip()
            user = str(item.get("user", "")).strip()
            pwd = str(item.get("password", "x") or "x").strip()
            if idx > 0 and not url and not user:
                continue
            warnings.extend(validate_pool_entry(url, user))
            cleaned_extra = _strip_password_flag(base_extra)
            full_extra = f"-p {pwd} {cleaned_extra}".strip()
            entries.append(PoolEntry(url=url, user=user, extra_args=full_extra))

        if not entries:
            raise ValidationError("Pool 1 URL and wallet/worker are required.")
        while len(entries) < 3:
            entries.append(entries[-1])

        client = self._client_for(ip)
        state_info = check_write_state(client, wait=False)

        result: dict[str, Any] = {
            "ip": ip,
            "dry_run": dry_run,
            "method": "ftp" if via_ftp else "api",
            "device_state": state_info.state.value,
            "algo": algo,
            "pools": [e.to_dict() for e in entries],
            "warnings": warnings,
        }
        if dry_run:
            return result

        backup = create_backup(ip, self.cfg, note=f"dashboard pool-set algo={algo}", client=client)
        result["backup_dir"] = backup.backup_dir

        if via_ftp:
            with K10FtpClient(ip, self.cfg.ftp) as ftp:
                cur_fw = ftp.read_current_firmware_dir()
                gcsv_path = posixpath.join(cur_fw, "global.csv")
                gcsv = GlobalCsv.parse(ftp.read_text(gcsv_path))
                gcsv.set_pools(entries)
                gcsv.set_scalar("algo", algo, "string")
                ftp.write_text(gcsv_path, gcsv.serialize())
            result["applied"] = True
        else:
            echoes = [client.set_pool_algo(algo)]
            for idx, entry in enumerate(entries, start=1):
                echoes.append(client.set_pool_slot(idx, entry.url, entry.user, entry.extra_args))
            result["applied"] = True
            result["echoes"] = echoes

        self.store.record_event(
            ip,
            "info",
            "pool",
            f"Updated pools via {result['method']} (algo={algo}, pool1={entries[0].url})",
        )
        return result

    def get_miner_config(self, ip: str) -> dict[str, Any]:
        client = self._client_for(ip)
        with K10FtpClient(ip, self.cfg.ftp) as ftp:
            cur_fw = ftp.read_current_firmware_dir()
            setcfg = SetConfigCsv.parse(ftp.read_text(posixpath.join(cur_fw, "setconfig.csv")))
            dev_limits = {}
            try:
                dev_limits = parse_freq_uplimit_csv(
                    ftp.read_text(posixpath.join(cur_fw, "freq_uplimit.csv"))
                )
            except FtpError:
                pass
        auto_mode = client.get_auto_adjust_mode()
        init_freq = client.get_init_freq()
        auto_adj = client.get_auto_adj_init_freq()
        merged = merge_algo_limits(self.cfg.algo_limits, dev_limits)
        return {
            "ip": ip,
            "firmware_dir": cur_fw,
            "setconfig": setcfg.to_dict(),
            "freq_auto_mode": auto_mode,
            "init_freq": _to_int_list(init_freq),
            "auto_adj_init_freq": _to_int_list(auto_adj),
            "freq_uplimit": limits_to_dict(merged),
        }

    def set_miner_config(self, ip: str, payload: dict[str, Any]) -> dict[str, Any]:
        dry_run = bool(payload.get("dry_run", True))
        force_freq = bool(payload.get("i_know_what_im_doing", False))
        ops: list[tuple[str, Any]] = []

        if payload.get("fan_auto"):
            ops.append(("setAutoFanSpeed", "true"))
        elif payload.get("fan") not in (None, ""):
            ops.append(("setFanSpeed", validate_fan_rpm(int(payload["fan"]))))

        if payload.get("voltage") not in (None, ""):
            ops.append(("setVoltage", validate_voltage(float(payload["voltage"]))))
        if payload.get("board_temp") not in (None, ""):
            ops.append(("setBoardTmpThreshold", validate_board_temp_limit(int(payload["board_temp"]))))
        if payload.get("psu_temp") not in (None, ""):
            ops.append(("setPwrTmpThreshold", validate_psu_temp_limit(int(payload["psu_temp"]))))
        if payload.get("current_limit") not in (None, ""):
            ops.append(("setCurThreshold", validate_current_limit(int(payload["current_limit"]))))
        if payload.get("target_temp") not in (None, ""):
            ops.append(("setAdjTemper", validate_target_temp(int(payload["target_temp"]))))

        req_freq: int | None = None
        if payload.get("freq_auto") not in (None, ""):
            req_freq = int(payload["freq_auto"])
            ops.append(("set190AutoAdjAllInitFreq", req_freq))
        elif payload.get("freq") not in (None, ""):
            req_freq = int(payload["freq"])
            ops.append(("set190InitFreq", req_freq))

        if payload.get("save_mids"):
            ops.append(("saveMidsFreq", None))

        if not ops:
            raise ValidationError("No hardware parameters specified.")

        client = self._client_for(ip)
        state_info = check_write_state(client, wait=False)

        if req_freq is not None:
            dev_limits = {}
            try:
                with K10FtpClient(ip, self.cfg.ftp) as ftp:
                    cur_fw = ftp.read_current_firmware_dir()
                    dev_limits = parse_freq_uplimit_csv(
                        ftp.read_text(posixpath.join(cur_fw, "freq_uplimit.csv"))
                    )
            except (FtpError, ConfigError):
                pass
            merged = merge_algo_limits(self.cfg.algo_limits, dev_limits)
            algo = str(payload.get("algo") or state_info.algo or "").strip().lower()
            validate_frequency(req_freq, algo, merged, force_override=force_freq)

        result: dict[str, Any] = {
            "ip": ip,
            "dry_run": dry_run,
            "device_state": state_info.state.value,
            "algo": state_info.algo,
            "operations": [{"command": k, "value": v} for k, v in ops],
        }
        if dry_run:
            return result

        backup = create_backup(ip, self.cfg, note="dashboard config-set", client=client)
        result["backup_dir"] = backup.backup_dir
        applied: list[dict[str, Any]] = []
        for cmd_name, val in ops:
            if cmd_name == "setFanSpeed":
                echo = client.set_fan_speed(val)
            elif cmd_name == "setAutoFanSpeed":
                echo = client.set_auto_fan_speed()
            elif cmd_name == "setVoltage":
                echo = client.set_voltage(val)
            elif cmd_name == "setBoardTmpThreshold":
                echo = client.set_board_temp_threshold(val)
            elif cmd_name == "setPwrTmpThreshold":
                echo = client.set_psu_temp_threshold(val)
            elif cmd_name == "setCurThreshold":
                echo = client.set_current_threshold(val)
            elif cmd_name == "setAdjTemper":
                echo = client.set_adj_temp(val)
            elif cmd_name == "set190InitFreq":
                echo = client.set_init_freq(val)
            elif cmd_name == "set190AutoAdjAllInitFreq":
                echo = client.set_auto_adj_freq(val)
            elif cmd_name == "saveMidsFreq":
                echo = client.save_mids_freq()
            else:
                raise ValidationError(f"Unknown op: {cmd_name}")
            applied.append({"command": cmd_name, "value": val, "echo": echo})
        result["applied"] = applied
        self.store.record_event(
            ip, "info", "config", f"Applied {len(applied)} tuning change(s) from dashboard"
        )
        return result

    # ---- Async Firmware Upload & Hashboard Image Burn Jobs ----

    def start_firmware_upload_job(
        self,
        ip: str,
        *,
        source_dir: str,
        overwrite_global: bool = False,
        reboot: bool = True,
    ) -> dict[str, Any]:
        if self.jobs.has_running_for_ip(ip):
            raise RuntimeError(f"Another upload/burn job is already running for {ip}.")
        # Pre-flight validation synchronously before launching background thread
        preview = upload_firmware(
            ip,
            self.cfg,
            source_dir,
            overwrite_global=overwrite_global,
            reboot=reboot,
            dry_run=True,
        )
        job = self.jobs.create(
            "firmware_upload",
            ip,
            f"Uploading control-board firmware {preview['package']['version']}...",
        )
        self.jobs.update(
            job.id,
            phase="backup",
            percent=2.0,
            log=f"Validated package {preview['package']['version']} ({preview['package']['file_count']} files)",
        )

        def _worker() -> None:
            try:
                def _on_file(fname: str, idx: int, total: int) -> None:
                    self.jobs.update(
                        job.id,
                        phase="uploading",
                        message=f"Uploading [{idx}/{total}] {fname}",
                        log=f"Uploading [{idx}/{total}] {fname}",
                    )

                def _on_bytes(fname: str, done: int, total: int) -> None:
                    pct = 5.0 + (85.0 * done / total) if total > 0 else 50.0
                    mb_done = done / (1024 * 1024)
                    mb_tot = total / (1024 * 1024)
                    self.jobs.update(
                        job.id,
                        phase="uploading",
                        percent=pct,
                        message=f"Uploading {fname} ({mb_done:.2f} / {mb_tot:.2f} MiB)",
                    )

                res = upload_firmware(
                    ip,
                    self.cfg,
                    source_dir,
                    overwrite_global=overwrite_global,
                    reboot=reboot,
                    dry_run=False,
                    on_progress=_on_file,
                    on_bytes=_on_bytes,
                )
                self.jobs.update(
                    job.id,
                    status="done",
                    phase="complete",
                    percent=100.0,
                    message=f"Firmware {res['package']['version']} activated"
                    + (" & rebooting" if reboot else ""),
                    log=f"Activated {res['target_firmware']} (backup: {res.get('backup_dir')})",
                    result=res,
                )
                self.store.record_event(
                    ip, "info", "firmware", f"Uploaded and activated firmware {res['package']['version']}"
                )
            except Exception as exc:
                self.jobs.update(
                    job.id,
                    status="error",
                    phase="failed",
                    message=f"Upload failed: {exc}",
                    log=f"ERROR: {exc}",
                    error=str(exc),
                )
                self.store.record_event(ip, "critical", "firmware", f"Firmware upload failed: {exc}")

        threading.Thread(target=_worker, name=f"k10-fw-{job.id}", daemon=True).start()
        return self.jobs.get(job.id) or job.to_dict()

    def start_image_burn_job(
        self,
        ip: str,
        *,
        local_img: str | None = None,
        remote_name: str | None = None,
    ) -> dict[str, Any]:
        if self.jobs.has_running_for_ip(ip):
            raise RuntimeError(f"Another upload/burn job is already running for {ip}.")
        if not local_img and not remote_name:
            raise BurnError("Provide either local `img_path` or `remote_name` to burn.")

        if local_img:
            preview = burn_algorithm_image(ip, self.cfg, local_img, dry_run=True)
            label = Path(local_img).name
        else:
            preview = burn_remote_image(ip, self.cfg, str(remote_name), dry_run=True)
            label = str(remote_name)

        job = self.jobs.create("image_burn", ip, f"Starting hashboard image burn: {label}")
        self.jobs.update(
            job.id,
            phase="preparing",
            percent=1.0,
            log=f"Starting burn of {label} ({preview.get('size_mb')} MiB) — expect 40-60 min",
        )

        def _worker() -> None:
            try:
                def _on_upload(sent: int, total: int) -> None:
                    # Allocate 0..25% to FTP upload, 25..100% to on-device FPGA burn
                    pct = (25.0 * sent / total) if total > 0 else 10.0
                    self.jobs.update(
                        job.id,
                        phase="uploading",
                        percent=pct,
                        message=f"Uploading {label}: {sent/(1024*1024):.1f} / {total/(1024*1024):.1f} MiB",
                    )

                def _on_tick(snap: dict[str, Any], elapsed: float) -> None:
                    prog = snap.get("progress", -1)
                    base = 25.0 if local_img else 5.0
                    pct = base + ((100.0 - base) * max(0, prog) / 100.0) if prog >= 0 else base
                    mins = int(elapsed // 60)
                    secs = int(elapsed % 60)
                    msg = f"Burning hashboards: {prog if prog >= 0 else 0}% (state={snap.get('state')}, {mins}m {secs:02d}s)"
                    self.jobs.update(
                        job.id,
                        phase="programming",
                        percent=pct,
                        message=msg,
                        log=msg,
                    )

                if local_img:
                    res = burn_algorithm_image(
                        ip,
                        self.cfg,
                        local_img,
                        dry_run=False,
                        wait_completion=True,
                        poll_interval=15.0,
                        on_upload_progress=_on_upload,
                        on_burn_tick=_on_tick,
                    )
                else:
                    res = burn_remote_image(
                        ip,
                        self.cfg,
                        str(remote_name),
                        dry_run=False,
                        wait_completion=True,
                        poll_interval=15.0,
                        on_burn_tick=_on_tick,
                    )
                self.jobs.update(
                    job.id,
                    status="done",
                    phase="complete",
                    percent=100.0,
                    message=f"Hashboard image burn complete: {label}",
                    log=f"Completed burn of {label}",
                    result=res,
                )
                self.store.record_event(ip, "info", "burn", f"Hashboard image burn finished: {label}")
            except Exception as exc:
                self.jobs.update(
                    job.id,
                    status="error",
                    phase="failed",
                    message=f"Burn failed: {exc}",
                    log=f"ERROR: {exc}",
                    error=str(exc),
                )
                self.store.record_event(ip, "critical", "burn", f"Hashboard image burn failed: {exc}")

        threading.Thread(target=_worker, name=f"k10-burn-{job.id}", daemon=True).start()
        return self.jobs.get(job.id) or job.to_dict()

    def render_prometheus_metrics(self) -> str:
        lines: list[str] = [
            "# HELP k10_up Whether the K10 manager API is reachable (1=up, 0=down).",
            "# TYPE k10_up gauge",
            "# HELP k10_hashrate_ghs Current miner hashrate reported by manager.",
            "# TYPE k10_hashrate_ghs gauge",
            "# HELP k10_board_avg_temp_celsius Average hashboard temperature in Celsius.",
            "# TYPE k10_board_avg_temp_celsius gauge",
            "# HELP k10_max_board_temp_celsius Max hashboard temperature in Celsius.",
            "# TYPE k10_max_board_temp_celsius gauge",
            "# HELP k10_max_chip_temp_celsius Max FPGA chip temperature in Celsius.",
            "# TYPE k10_max_chip_temp_celsius gauge",
            "# HELP k10_max_psu_temp_celsius Max PSU temperature in Celsius.",
            "# TYPE k10_max_psu_temp_celsius gauge",
            "# HELP k10_fan_rpm Fan tachometer reading in RPM.",
            "# TYPE k10_fan_rpm gauge",
            "# HELP k10_psu_voltage_volts Average PSU output voltage in Volts.",
            "# TYPE k10_psu_voltage_volts gauge",
            "# HELP k10_psu_current_amps Total PSU output current in Amps.",
            "# TYPE k10_psu_current_amps gauge",
            "# HELP k10_hash_errors_total Cumulative hash errors reported by manager.",
            "# TYPE k10_hash_errors_total counter",
            "# HELP k10_state Miner operating state (1 for active state).",
            "# TYPE k10_state gauge",
            "# HELP k10_system_uptime_seconds Control board uptime in seconds.",
            "# TYPE k10_system_uptime_seconds gauge",
        ]
        with self._lock:
            snapshots = dict(self._latest)

        for ip in self.list_miners():
            st = snapshots.get(ip)
            up = 1 if (st and st.reachable and st.manager) else 0
            lines.append(f'k10_up{{miner="{ip}"}} {up}')
            if not up or st is None or st.manager is None:
                continue
            m = st.manager
            lbl = f'miner="{ip}",algo="{m.algo}",version="{m.version}"'
            if m.hashrate_miner is not None:
                lines.append(f"k10_hashrate_ghs{{{lbl}}} {m.hashrate_miner}")
            if m.board_avg_temp is not None:
                lines.append(f"k10_board_avg_temp_celsius{{{lbl}}} {m.board_avg_temp}")
            if m.max_board_temp is not None:
                lines.append(f"k10_max_board_temp_celsius{{{lbl}}} {m.max_board_temp}")
            if m.max_chip_temp is not None:
                lines.append(f"k10_max_chip_temp_celsius{{{lbl}}} {m.max_chip_temp}")
            if m.max_psu_temp is not None:
                lines.append(f"k10_max_psu_temp_celsius{{{lbl}}} {m.max_psu_temp}")
            for idx, rpm in enumerate(m.fans, start=1):
                lines.append(f'k10_fan_rpm{{miner="{ip}",fan="{idx}"}} {rpm}')
            if m.avg_voltage is not None:
                lines.append(f"k10_psu_voltage_volts{{{lbl}}} {m.avg_voltage}")
            lines.append(f"k10_psu_current_amps{{{lbl}}} {m.total_current}")
            lines.append(f"k10_hash_errors_total{{{lbl}}} {m.hash_error}")
            lines.append(f"k10_system_uptime_seconds{{{lbl}}} {m.system_uptime}")
            for state_enum in MinerState:
                val = 1 if m.state == state_enum else 0
                lines.append(f'k10_state{{miner="{ip}",state="{state_enum.value}"}} {val}')
        return "\n".join(lines) + "\n"

    def run_control_action(self, ip: str, action: str) -> dict[str, Any]:
        """Execute an explicit state-guarded control action from the dashboard UI."""
        client = self._client_for(ip)
        if action not in ("flash-led", "led-off"):
            check_write_state(client, wait=False)

        if action == "start":
            ok = client.start()
        elif action == "stop":
            ok = client.stop()
        elif action == "reboot":
            ok = client.reboot()
        elif action == "flash-led":
            ok = client.led_on()
            if ok:
                with self._lock:
                    self._led_states[ip] = True
        elif action == "led-off":
            ok = client.led_off()
            if ok:
                with self._lock:
                    self._led_states[ip] = False
        elif action == "allow-load":
            ok = client.allow_load_image()
        elif action == "forbid-load":
            ok = client.forbid_load_image()
        else:
            raise ValueError(f"Unsupported control action: {action!r}")

        self.store.record_event(ip, "info", "control", f"Dashboard action `{action}` executed (ok={ok})")
        return {"ok": ok, "ip": ip, "action": action, "led_on": self._led_states.get(ip, False)}


def _make_handler(runtime: DashboardRuntime) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _send_json(self, payload: Any, status: int = HTTPStatus.OK) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _send_text(self, text: str, content_type: str, status: int = HTTPStatus.OK) -> None:
            body = text.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _read_json_body(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0") or 0)
            if length <= 0 or length > 262144:
                return {}
            raw = self.rfile.read(length)
            return json.loads(raw.decode("utf-8"))

        def do_GET(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            qs = urllib.parse.parse_qs(parsed.query)

            try:
                if path in ("/", "/index.html"):
                    html = WEB_INDEX_PATH.read_text(encoding="utf-8")
                    self._send_text(html, "text/html; charset=utf-8")
                    return

                if path == "/metrics":
                    self._send_text(
                        runtime.render_prometheus_metrics(),
                        "text/plain; version=0.0.4; charset=utf-8",
                    )
                    return

                if path == "/api/health":
                    self._send_json(runtime.get_health())
                    return

                if path == "/api/miners":
                    self._send_json(runtime.get_overview())
                    return

                if path == "/api/local/assets":
                    self._send_json(discover_local_assets(runtime.cfg))
                    return

                if path == "/api/jobs":
                    ip = qs.get("ip", [None])[0]
                    self._send_json({"jobs": runtime.jobs.list_all(ip=ip)})
                    return

                if path.startswith("/api/jobs/"):
                    jid = urllib.parse.unquote(path[len("/api/jobs/") :].strip("/"))
                    job = runtime.jobs.get(jid)
                    if not job:
                        self._send_json({"error": "Job not found"}, status=HTTPStatus.NOT_FOUND)
                    else:
                        self._send_json(job)
                    return

                if path == "/api/events":
                    ip = qs.get("ip", [None])[0]
                    limit = min(500, max(1, int(qs.get("limit", ["100"])[0])))
                    self._send_json({"events": runtime.store.get_events(ip=ip, limit=limit)})
                    return

                if path.startswith("/api/miners/"):
                    parts = [urllib.parse.unquote(p) for p in path[len("/api/miners/") :].split("/") if p]
                    if len(parts) == 2:
                        ip, sub = parts
                        if sub == "status":
                            if qs.get("live", ["0"])[0] == "1":
                                st = runtime.poll_one(ip)
                                self._send_json(st.to_dict())
                            else:
                                snap = runtime.store.get_latest_snapshot(ip)
                                if snap is None:
                                    st = runtime.poll_one(ip)
                                    snap = st.to_dict()
                                self._send_json(snap)
                            return
                        if sub == "history":
                            rng = qs.get("range", ["24h"])[0]
                            since_s, bucket_s = RANGE_TO_SECONDS.get(rng, (86400, 60))
                            points = runtime.store.get_rollup_history(
                                ip, since_seconds=since_s, bucket_seconds=bucket_s
                            )
                            self._send_json({"ip": ip, "range": rng, "bucket_seconds": bucket_s, "points": points})
                            return
                        if sub == "states":
                            rng = qs.get("range", ["24h"])[0]
                            since_s, _ = RANGE_TO_SECONDS.get(rng, (86400, 60))
                            items = runtime.store.get_state_timeline(ip, since_seconds=since_s)
                            self._send_json({"ip": ip, "range": rng, "transitions": items})
                            return
                        if sub == "pool":
                            self._send_json(runtime.get_miner_pool(ip))
                            return
                        if sub == "config":
                            self._send_json(runtime.get_miner_config(ip))
                            return
                        if sub == "firmware":
                            self._send_json(list_remote_firmwares(ip, runtime.cfg))
                            return
                        if sub == "images":
                            self._send_json(list_remote_images(ip, runtime.cfg))
                            return
                        if sub == "backups":
                            self._send_json({"ip": ip, "backups": list_backups(runtime.cfg, ip=ip)})
                            return

                self._send_json({"error": "Not found"}, status=HTTPStatus.NOT_FOUND)
            except (ConfigError, ProtocolError, FtpError, FirmwareError, BurnError, ValidationError) as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)

        def do_POST(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            try:
                body = self._read_json_body()
            except Exception as exc:
                self._send_json({"error": f"Invalid JSON body: {exc}"}, status=HTTPStatus.BAD_REQUEST)
                return

            try:
                if path == "/api/local/browse":
                    kind = str(body.get("kind", "folder")).strip()
                    chosen = native_macos_browse(kind)
                    self._send_json({"path": chosen, "cancelled": chosen is None})
                    return

                if path == "/api/miners/add":
                    ip = str(body.get("ip", "")).strip()
                    if not ip:
                        self._send_json({"error": "Missing 'ip'"}, status=HTTPStatus.BAD_REQUEST)
                        return
                    added = runtime.add_miner(ip)
                    st = runtime.poll_one(ip)
                    self._send_json({"added": added, "ip": ip, "status": st.to_dict()})
                    return

                if path == "/api/miners/scan":
                    subnets = body.get("subnets") or runtime.cfg.scan.subnets
                    found = scan_miners(
                        api_cfg=runtime.cfg.api,
                        scan_cfg=runtime.cfg.scan,
                        subnets=subnets,
                        use_broadcast=True,
                        use_sweep=True,
                    )
                    for m in found:
                        runtime.add_miner(m.ip)
                    self._send_json({"found": [m.to_dict() for m in found]})
                    return

                if path.startswith("/api/miners/"):
                    parts = [urllib.parse.unquote(p) for p in path[len("/api/miners/") :].split("/") if p]
                    if len(parts) == 2:
                        ip, sub = parts
                        if sub == "control":
                            action = str(body.get("action", "")).strip()
                            res = runtime.run_control_action(ip, action)
                            self._send_json(res)
                            return
                        if sub == "pool":
                            res = runtime.set_miner_pool(ip, body)
                            self._send_json(res)
                            return
                        if sub == "config":
                            res = runtime.set_miner_config(ip, body)
                            self._send_json(res)
                            return
                        if sub == "backup":
                            note = str(body.get("note", "dashboard manual snapshot") or "")
                            res = create_backup(ip, runtime.cfg, note=note, client=runtime._client_for(ip))
                            runtime.store.record_event(ip, "info", "backup", f"Created backup {res.backup_dir}")
                            self._send_json(res.to_dict())
                            return
                        if sub == "remark":
                            remark = str(body.get("remark", ""))
                            ok = runtime._client_for(ip).modify_remark(remark)
                            runtime.store.record_event(ip, "info", "config", f"Updated remark to {remark!r}")
                            self._send_json({"ok": ok, "ip": ip, "remark": remark})
                            return
                        if sub == "network":
                            import ipaddress as _ipaddr

                            new_ip = str(body.get("ip", "")).strip()
                            netmask = str(body.get("netmask", "")).strip()
                            gateway = str(body.get("gateway", "")).strip()
                            dns = str(body.get("dns", "")).strip() or None
                            dry_run = bool(body.get("dry_run", True))
                            for lbl, val in (("ip", new_ip), ("netmask", netmask), ("gateway", gateway)):
                                try:
                                    _ipaddr.IPv4Address(val)
                                except ValueError as exc:
                                    raise ValidationError(f"Invalid {lbl}: {val!r}") from exc
                            if dns:
                                try:
                                    _ipaddr.IPv4Address(dns)
                                except ValueError as exc:
                                    raise ValidationError(f"Invalid dns: {dns!r}") from exc
                            client = runtime._client_for(ip)
                            state_info = check_write_state(client, wait=False)
                            res = {
                                "ip": ip,
                                "dry_run": dry_run,
                                "device_state": state_info.state.value,
                                "new_ip": new_ip,
                                "netmask": netmask,
                                "gateway": gateway,
                                "dns": dns,
                            }
                            if not dry_run:
                                bak = create_backup(ip, runtime.cfg, note=f"pre-set-network {new_ip}", client=client)
                                res["backup_dir"] = bak.backup_dir
                                res["ok"] = client.set_network(new_ip, gateway, netmask, dns)
                                runtime.store.record_event(
                                    ip, "info", "network", f"Static IP set to {new_ip}/{netmask} gw {gateway}"
                                )
                            self._send_json(res)
                            return
                    elif len(parts) == 3:
                        ip, group, action = parts
                        if group == "firmware" and action == "upload":
                            src_dir = str(body.get("dir", "")).strip()
                            if not src_dir:
                                raise FirmwareError("Select or enter a local firmware folder first.")
                            overwrite_global = bool(body.get("overwrite_global", False))
                            reboot = bool(body.get("reboot", True))
                            dry_run = bool(body.get("dry_run", True))
                            if dry_run:
                                res = upload_firmware(
                                    ip,
                                    runtime.cfg,
                                    src_dir,
                                    overwrite_global=overwrite_global,
                                    reboot=reboot,
                                    dry_run=True,
                                )
                                self._send_json(res)
                            else:
                                job = runtime.start_firmware_upload_job(
                                    ip,
                                    source_dir=src_dir,
                                    overwrite_global=overwrite_global,
                                    reboot=reboot,
                                )
                                self._send_json({"job": job}, status=HTTPStatus.ACCEPTED)
                            return
                        if group == "firmware" and action == "rollback":
                            target = str(body.get("to", "")).strip() or None
                            reboot = bool(body.get("reboot", True))
                            dry_run = bool(body.get("dry_run", True))
                            res = rollback_firmware(
                                ip,
                                runtime.cfg,
                                target_version=target,
                                reboot=reboot,
                                dry_run=dry_run,
                            )
                            if not dry_run:
                                runtime.store.record_event(
                                    ip, "info", "firmware", f"Rolled back firmware to {res['to_firmware']}"
                                )
                            self._send_json(res)
                            return
                        if group == "images" and action == "burn":
                            local_img = str(body.get("img_path", "")).strip() or None
                            remote_name = str(body.get("remote_name", "")).strip() or None
                            dry_run = bool(body.get("dry_run", True))
                            if dry_run:
                                if local_img:
                                    res = burn_algorithm_image(ip, runtime.cfg, local_img, dry_run=True)
                                elif remote_name:
                                    res = burn_remote_image(ip, runtime.cfg, remote_name, dry_run=True)
                                else:
                                    raise BurnError("Select a local `.img` file or an existing image on the board.")
                                self._send_json(res)
                            else:
                                job = runtime.start_image_burn_job(
                                    ip, local_img=local_img, remote_name=remote_name
                                )
                                self._send_json({"job": job}, status=HTTPStatus.ACCEPTED)
                            return

                self._send_json({"error": "Not found"}, status=HTTPStatus.NOT_FOUND)
            except (
                ConfigError,
                ProtocolError,
                FtpError,
                FirmwareError,
                BurnError,
                ValidationError,
                ValueError,
                RuntimeError,
            ) as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.CONFLICT)

    return Handler


def create_http_server(
    runtime: DashboardRuntime,
    *,
    host: str = "127.0.0.1",
    port: int = 8510,
) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer((host, port), _make_handler(runtime))
    server.daemon_threads = True
    return server


def run_dashboard_server(
    cfg: AppConfig,
    *,
    host: str | None = None,
    port: int | None = None,
    miners: list[str] | None = None,
    poll_interval: int | None = None,
    db_path: Path | str | None = None,
) -> None:
    bind_host = host or cfg.dashboard.host
    bind_port = port if port is not None else cfg.dashboard.port
    runtime = DashboardRuntime(
        cfg,
        miners=miners,
        poll_interval=poll_interval,
        db_path=db_path,
    )
    server = create_http_server(runtime, host=bind_host, port=bind_port)
    runtime.start_poller()

    def _shutdown(_signum: int, _frame: Any) -> None:
        threading.Thread(target=server.shutdown, daemon=True).start()

    try:
        signal.signal(signal.SIGTERM, _shutdown)
    except ValueError:
        pass

    print(
        f"k10ctl dashboard v{__version__} listening on http://{bind_host}:{bind_port} "
        f"(miners={runtime.list_miners()}, interval={runtime.poll_interval}s, db={runtime.store.db_path})",
        flush=True,
    )
    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        runtime.stop_poller()
