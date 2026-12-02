"""Pre-write backup & restore for SuperScalar K10 / CRS10 devices.

Every device write first snapshots `/app/firmware/current` and the active
firmware's configuration files into:
    ~/.k10ctl/backups/<ip>/<YYYYMMDD_HHMMSS>/
"""

from __future__ import annotations

import json
import posixpath
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from k10ctl.config import AppConfig
from k10ctl.ftp_client import FtpError, K10FtpClient
from k10ctl.protocol import K10Client, ProtocolError

# Per-device config & calibration files preserved on backup / firmware upgrade
BACKUP_CANDIDATE_FILES = (
    "global.csv",
    "setconfig.csv",
    "freq_uplimit.csv",
    "up_frequence_config.csv",
    "chipid.csv",
    "unbind_s0.csv",
    "unbind_s1.csv",
    "unbind_s2.csv",
    "config.csv",
    "main_config.json",
    "freq.ini",
    "mids_freq.csv",
    "chip_freq_file.csv",
    "mid_freq_file.csv",
    "pll_freq_file.csv",
    "runtime.csv",
)

RESTORABLE_CONFIG_FILES = (
    "global.csv",
    "setconfig.csv",
    "freq_uplimit.csv",
    "up_frequence_config.csv",
    "unbind_s0.csv",
    "unbind_s1.csv",
    "unbind_s2.csv",
    "config.csv",
    "main_config.json",
    "freq.ini",
)


@dataclass
class BackupResult:
    ip: str
    timestamp: str
    backup_dir: str
    current_firmware: str
    files: list[str] = field(default_factory=list)
    note: str = ""
    has_status_snapshot: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def create_backup(
    ip: str,
    cfg: AppConfig,
    *,
    note: str = "",
    client: K10Client | None = None,
    ftp: K10FtpClient | None = None,
) -> BackupResult:
    """Pull `/app/firmware/current` + active config files to ~/.k10ctl/backups/<ip>/<ts>/."""
    now = datetime.now(timezone.utc)
    ts_dir = now.strftime("%Y%m%d_%H%M%S_%f")[:18]
    backup_dir = cfg.backups_dir / ip / ts_dir
    backup_dir.mkdir(parents=True, exist_ok=True)

    own_ftp = ftp is None
    ftp_client = ftp if ftp is not None else K10FtpClient(ip, cfg.ftp)
    if own_ftp:
        ftp_client.connect()

    saved_files: list[str] = []
    current_fw = ""
    try:
        current_fw = ftp_client.read_current_firmware_dir()
        (backup_dir / "current").write_text(current_fw + "\n", encoding="utf-8")
        saved_files.append("current")

        remote_entries = {e["name"] for e in ftp_client.list_dir(current_fw) if e["type"] == "file"}
        for fname in BACKUP_CANDIDATE_FILES:
            if fname in remote_entries:
                remote_path = posixpath.join(current_fw, fname)
                try:
                    ftp_client.download_file(remote_path, backup_dir / fname)
                    saved_files.append(fname)
                except FtpError:
                    pass
    finally:
        if own_ftp:
            ftp_client.close()

    # Best-effort telemetry snapshot
    has_status = False
    api_client = client or K10Client(
        ip,
        manager_port=cfg.api.manager_port,
        miner_ports=cfg.api.miner_ports,
        timeout=cfg.api.timeout,
        api_password=cfg.api.password,
    )
    try:
        status = api_client.get_mng_status()
        (backup_dir / "getMngStatus.json").write_text(
            json.dumps(status, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        has_status = True
    except ProtocolError:
        pass

    result = BackupResult(
        ip=ip,
        timestamp=now.isoformat(),
        backup_dir=str(backup_dir),
        current_firmware=current_fw,
        files=saved_files,
        note=note,
        has_status_snapshot=has_status,
    )
    (backup_dir / "manifest.json").write_text(
        json.dumps(result.to_dict(), indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    return result


def list_backups(cfg: AppConfig, ip: str | None = None) -> list[dict[str, Any]]:
    """List saved backups (newest first), optionally filtered to a single miner IP."""
    if not cfg.backups_dir.exists():
        return []
    ip_dirs = [cfg.backups_dir / ip] if ip else sorted(cfg.backups_dir.iterdir())
    records: list[dict[str, Any]] = []
    for ip_dir in ip_dirs:
        if not ip_dir.is_dir():
            continue
        for ts_dir in sorted(ip_dir.iterdir(), reverse=True):
            if not ts_dir.is_dir():
                continue
            manifest_path = ts_dir / "manifest.json"
            if manifest_path.exists():
                try:
                    data = json.loads(manifest_path.read_text(encoding="utf-8"))
                    data["backup_dir"] = str(ts_dir)
                    records.append(data)
                    continue
                except Exception:
                    pass
            cur = ""
            if (ts_dir / "current").exists():
                cur = (ts_dir / "current").read_text(encoding="utf-8").strip()
            records.append(
                {
                    "ip": ip_dir.name,
                    "timestamp": ts_dir.name,
                    "backup_dir": str(ts_dir),
                    "current_firmware": cur,
                    "files": sorted(p.name for p in ts_dir.iterdir() if p.is_file()),
                    "note": "",
                }
            )
    records.sort(key=lambda r: str(r.get("timestamp", "")), reverse=True)
    return records


def resolve_backup_dir(cfg: AppConfig, ip: str, ref: str) -> Path:
    """Resolve `latest`, a timestamp folder name, or an explicit path."""
    if ref == "latest":
        items = list_backups(cfg, ip=ip)
        if not items:
            raise FileNotFoundError(f"No backups found for {ip} under {cfg.backups_dir / ip}")
        return Path(items[0]["backup_dir"])
    candidate = Path(ref).expanduser()
    if candidate.is_dir():
        return candidate
    by_name = cfg.backups_dir / ip / ref
    if by_name.is_dir():
        return by_name
    raise FileNotFoundError(f"Backup {ref!r} not found.")


def restore_backup(
    ip: str,
    cfg: AppConfig,
    backup_ref: str,
    *,
    restore_pointer: bool = False,
    dry_run: bool = True,
    wait_safe_state: bool = False,
) -> dict[str, Any]:
    """Restore config files (and optionally `current` pointer) from a backup."""
    from k10ctl.safety import check_write_state

    bdir = resolve_backup_dir(cfg, ip, backup_ref)
    target_current = (bdir / "current").read_text(encoding="utf-8").strip() if (bdir / "current").exists() else ""
    files_to_restore = [
        bdir / fname
        for fname in RESTORABLE_CONFIG_FILES
        if (bdir / fname).is_file()
    ]

    client = K10Client(
        ip,
        manager_port=cfg.api.manager_port,
        miner_ports=cfg.api.miner_ports,
        timeout=cfg.api.timeout,
        api_password=cfg.api.password,
    )

    plan: dict[str, Any] = {
        "ip": ip,
        "backup_dir": str(bdir),
        "dry_run": dry_run,
        "restore_pointer": restore_pointer,
        "backup_current_firmware": target_current,
        "files": [f.name for f in files_to_restore],
        "actions": [],
    }

    with K10FtpClient(ip, cfg.ftp) as ftp:
        live_current = ftp.read_current_firmware_dir()
        dest_dir = target_current if (restore_pointer and target_current) else live_current
        plan["live_current_firmware"] = live_current
        plan["destination_firmware_dir"] = dest_dir

        if restore_pointer and target_current:
            if not ftp.exists(posixpath.join(target_current, "manager")):
                raise FtpError(
                    f"Cannot restore pointer to {target_current}: manager binary not found on device."
                )

        if dry_run:
            for f in files_to_restore:
                plan["actions"].append(f"FTP upload {f.name} -> {posixpath.join(dest_dir, f.name)}")
            if restore_pointer and target_current and target_current != live_current:
                plan["actions"].append(f"Write /app/firmware/current -> {target_current}")
            return plan

        check_write_state(client, wait=wait_safe_state)
        pre_backup = create_backup(ip, cfg, note=f"pre-restore from {bdir.name}", client=client, ftp=ftp)
        plan["pre_restore_backup"] = pre_backup.backup_dir

        for f in files_to_restore:
            remote = posixpath.join(dest_dir, f.name)
            ftp.upload_file(f, remote)
            plan["actions"].append(f"Uploaded {f.name} -> {remote}")

        if restore_pointer and target_current and target_current != live_current:
            ftp.write_current_firmware_dir(target_current)
            plan["actions"].append(f"Updated /app/firmware/current -> {target_current}")

    return plan
