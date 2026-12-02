"""Firmware packaging, staged pure-FTP upload, and rollback for K10 / CRS10.

Safety & design guarantees:
  - Uses pure FTP (MKD, STOR, SIZE, RNFR/RNTO) — ZERO `systemcmd|` shell writes.
  - Validates local firmware package (must contain `manager` and `miner` ARM ELFs).
  - Supports directory input OR archive input (`.zip`, `.tar.*`, `.7z` via `7zz`/`7z`, `.rar` via `unrar`).
  - Defaults to `dry_run=True` unless `--apply` is passed.
  - Preserves per-device identity/calibration files (`chipid.csv`, `unbind_s*.csv`,
    `setconfig.csv`, `global.csv`, `config.csv`, `main_config.json`, `freq.ini`, etc.).
  - Verifies uploaded `manager` & `miner` remote sizes via FTP `SIZE` before switching `current`.
  - Records rollback target in `~/.k10ctl/backups/<ip>/<ts>/manifest.json`.
"""

from __future__ import annotations

import posixpath
import shutil
import subprocess
import tarfile
import tempfile
import zipfile
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from k10ctl.backup import BACKUP_CANDIDATE_FILES, create_backup, list_backups
from k10ctl.config import AppConfig
from k10ctl.ftp_client import FtpError, K10FtpClient
from k10ctl.protocol import K10Client, SafetyError
from k10ctl.safety import check_write_state

REQUIRED_FW_FILES = ("manager", "miner")
ELF_MAGIC = b"\x7fELF"


class FirmwareError(RuntimeError):
    """Raised when firmware packaging, upload, verification, or rollback fails."""


@dataclass
class FirmwarePackage:
    version: str
    root_dir: Path
    files: list[Path] = field(default_factory=list)
    manager_size: int = 0
    miner_size: int = 0
    total_bytes: int = 0
    warnings: list[str] = field(default_factory=list)
    temp_dir: Path | None = None

    def cleanup(self) -> None:
        if self.temp_dir and self.temp_dir.exists():
            shutil.rmtree(self.temp_dir, ignore_errors=True)

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "root_dir": str(self.root_dir),
            "file_count": len(self.files),
            "files": [f.name for f in self.files],
            "manager_size": self.manager_size,
            "miner_size": self.miner_size,
            "total_bytes": self.total_bytes,
            "warnings": self.warnings,
        }


def _extract_archive(archive_path: Path) -> Path:
    tmp = Path(tempfile.mkdtemp(prefix="k10ctl_fw_"))
    suffix = archive_path.suffix.lower()
    name_lower = archive_path.name.lower()
    try:
        if suffix == ".zip":
            with zipfile.ZipFile(archive_path, "r") as zf:
                zf.extractall(tmp)
        elif name_lower.endswith((".tar.gz", ".tgz", ".tar.bz2", ".tar.xz", ".tar")):
            with tarfile.open(archive_path, "r:*") as tf:
                tf.extractall(tmp)
        elif suffix == ".7z":
            tool = shutil.which("7zz") or shutil.which("7z")
            if not tool:
                raise FirmwareError("Cannot extract .7z archive: install `7zz` (e.g. `brew install 7zip`).")
            res = subprocess.run([tool, "x", f"-o{tmp}", "-y", str(archive_path)], capture_output=True, text=True)
            if res.returncode != 0:
                raise FirmwareError(f"7z extraction failed: {res.stderr.strip()}")
        elif suffix == ".rar":
            tool = shutil.which("unrar") or shutil.which("unar")
            if not tool:
                raise FirmwareError("Cannot extract .rar archive: install `unrar` or `unar`.")
            cmd = [tool, "x", "-y", str(archive_path), str(tmp)] if tool.endswith("unrar") else [tool, "-o", str(tmp), str(archive_path)]
            res = subprocess.run(cmd, capture_output=True, text=True)
            if res.returncode != 0:
                raise FirmwareError(f"RAR extraction failed: {res.stderr.strip()}")
        else:
            raise FirmwareError(f"Unsupported firmware archive format: {archive_path.name}")
    except Exception:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    return tmp


def _find_firmware_root(base: Path) -> Path:
    if (base / "manager").is_file() and (base / "miner").is_file():
        return base
    for mgr in base.rglob("manager"):
        if mgr.is_file() and (mgr.parent / "miner").is_file():
            return mgr.parent
    raise FirmwareError(
        f"No valid firmware directory found under {base} (missing `manager` and/or `miner`)."
    )


def load_firmware_package(source: Path | str, *, version_override: str | None = None) -> FirmwarePackage:
    """Validate and inspect a local firmware directory or archive."""
    src = Path(source).expanduser().resolve()
    if not src.exists():
        raise FirmwareError(f"Firmware path does not exist: {src}")

    temp_dir: Path | None = None
    if src.is_file():
        temp_dir = _extract_archive(src)
        root = _find_firmware_root(temp_dir)
    elif src.is_dir():
        root = _find_firmware_root(src)
    else:
        raise FirmwareError(f"Invalid firmware source: {src}")

    version = (version_override or root.name).strip()
    if not version or "/" in version or ".." in version or version == "current":
        if temp_dir:
            shutil.rmtree(temp_dir, ignore_errors=True)
        raise FirmwareError(f"Invalid firmware version name: {version!r}")

    warnings: list[str] = []
    for req in REQUIRED_FW_FILES:
        p = root / req
        if not p.is_file():
            if temp_dir:
                shutil.rmtree(temp_dir, ignore_errors=True)
            raise FirmwareError(f"Firmware package missing required file: {req}")
        magic = p.read_bytes()[:4]
        if magic != ELF_MAGIC:
            warnings.append(f"{req} does not start with ELF magic (got {magic!r})")

    for expected in ("global.csv", "setconfig.csv", "freq_uplimit.csv"):
        if not (root / expected).is_file():
            warnings.append(f"Optional config file `{expected}` not present in package")

    files = sorted(
        p for p in root.iterdir()
        if p.is_file() and not p.name.startswith(".") and p.name != ".DS_Store"
    )
    total_bytes = sum(p.stat().st_size for p in files)
    return FirmwarePackage(
        version=version,
        root_dir=root,
        files=files,
        manager_size=(root / "manager").stat().st_size,
        miner_size=(root / "miner").stat().st_size,
        total_bytes=total_bytes,
        warnings=warnings,
        temp_dir=temp_dir,
    )


def list_remote_firmwares(ip: str, cfg: AppConfig) -> dict[str, Any]:
    """List installed firmware versions under `/app/firmware/` and active pointer."""
    with K10FtpClient(ip, cfg.ftp) as ftp:
        current_path = ftp.read_current_firmware_dir()
        current_name = posixpath.basename(current_path)
        entries = ftp.list_dir("/app/firmware")
        versions = []
        for entry in entries:
            if entry["type"] == "dir":
                versions.append(
                    {
                        "name": entry["name"],
                        "path": posixpath.join("/app/firmware", entry["name"]),
                        "active": entry["name"] == current_name,
                        "mtime": entry["mtime"],
                    }
                )
        versions.sort(key=lambda x: x["name"])
    return {
        "ip": ip,
        "current": current_path,
        "current_version": current_name,
        "installed": versions,
    }


def upload_firmware(
    ip: str,
    cfg: AppConfig,
    source: Path | str,
    *,
    version_override: str | None = None,
    overwrite_global: bool = False,
    reboot: bool = True,
    dry_run: bool = True,
    wait_safe_state: bool = False,
    on_progress: Callable[[str, int, int], None] | None = None,
    on_bytes: Callable[[str, int, int], None] | None = None,
) -> dict[str, Any]:
    """Staged firmware upload with backup, size verification, pointer swap, and rollback info."""
    pkg = load_firmware_package(source, version_override=version_override)
    try:
        remote_target = posixpath.join("/app/firmware", pkg.version)
        ts_tag = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        remote_staging = f"{remote_target}_staging_{ts_tag}"

        client = K10Client(
            ip,
            manager_port=cfg.api.manager_port,
            miner_ports=cfg.api.miner_ports,
            timeout=cfg.api.timeout,
            api_password=cfg.api.password,
        )

        # Check current live state (passive read)
        state_info = check_write_state(client, wait=wait_safe_state)

        with K10FtpClient(ip, cfg.ftp) as ftp:
            previous_current = ftp.read_current_firmware_dir()
            existing_dirs = {e["name"] for e in ftp.list_dir("/app/firmware") if e["type"] == "dir"}
            existing_prev_files = {
                e["name"] for e in ftp.list_dir(previous_current) if e["type"] == "file"
            }

            preserve_list = [
                fn
                for fn in BACKUP_CANDIDATE_FILES
                if fn in existing_prev_files
                and (fn != "global.csv" or not overwrite_global)
                and fn not in ("freq_uplimit.csv", "runtime.csv")
            ]

            steps: list[str] = [
                f"Backup {previous_current} & /app/firmware/current to ~/.k10ctl/backups/{ip}/<ts>/",
                f"Send `stop` to {ip}:5511",
                f"Create staging dir {remote_staging}",
                f"Upload {len(pkg.files)} files ({pkg.total_bytes:,} bytes) via FTP",
                f"Preserve {len(preserve_list)} device config files from {previous_current}: {', '.join(preserve_list) or 'none'}",
                f"Verify remote sizes: manager={pkg.manager_size}, miner={pkg.miner_size}",
            ]
            if pkg.version in existing_dirs:
                steps.append(
                    f"Archive existing {remote_target} -> {remote_target}_prev_{ts_tag}"
                )
            steps.append(f"Rename {remote_staging} -> {remote_target}")
            steps.append(f"Write /app/firmware/current -> {remote_target}")
            if reboot:
                steps.append(f"Send `reboot` to activate {pkg.version}")

            result: dict[str, Any] = {
                "ip": ip,
                "dry_run": dry_run,
                "package": pkg.to_dict(),
                "device_state": state_info.state.value,
                "previous_firmware": previous_current,
                "target_firmware": remote_target,
                "preserved_files": preserve_list,
                "overwrite_global": overwrite_global,
                "reboot": reboot,
                "steps": steps,
                "rollback_command": f"k10ctl firmware rollback {ip} --to {posixpath.basename(previous_current)} --apply",
            }

            if dry_run:
                return result

            # 1. Mandatory pre-write backup
            backup = create_backup(
                ip,
                cfg,
                note=f"pre-firmware-upload {pkg.version} (from {posixpath.basename(previous_current)})",
                client=client,
                ftp=ftp,
            )
            result["backup_dir"] = backup.backup_dir

            # 2. Stop mining cleanly
            client.stop()

            # 3. Create staging dir and upload all package files
            ftp.mkdir_p(remote_staging)
            uploaded_so_far = 0
            for idx, local_file in enumerate(pkg.files, start=1):
                remote_path = posixpath.join(remote_staging, local_file.name)
                if on_progress:
                    on_progress(local_file.name, idx, len(pkg.files))

                def _file_cb(sent_in_file: int, _file_total: int, base: int = uploaded_so_far, name: str = local_file.name) -> None:
                    if on_bytes:
                        on_bytes(name, base + sent_in_file, pkg.total_bytes)

                file_bytes = ftp.upload_file(local_file, remote_path, progress=_file_cb if on_bytes else None)
                uploaded_so_far += file_bytes
                if on_bytes:
                    on_bytes(local_file.name, uploaded_so_far, pkg.total_bytes)

            # 4. Re-upload preserved per-device config files from our fresh backup
            backup_path = Path(backup.backup_dir)
            for fn in preserve_list:
                local_preserved = backup_path / fn
                if local_preserved.is_file():
                    ftp.upload_file(local_preserved, posixpath.join(remote_staging, fn))

            # 5. Verify uploaded binary sizes strictly before touching `current`
            for bin_name, expected_size in (("manager", pkg.manager_size), ("miner", pkg.miner_size)):
                remote_bin = posixpath.join(remote_staging, bin_name)
                actual_size = ftp.size(remote_bin)
                if actual_size != expected_size:
                    raise FirmwareError(
                        f"Size mismatch for {remote_bin}: expected {expected_size}, got {actual_size}. "
                        f"Aborting before activating firmware (previous {previous_current} untouched)."
                    )

            # 6. Move existing target aside if present, then promote staging -> target
            if pkg.version in existing_dirs:
                archive_dir = f"{remote_target}_prev_{ts_tag}"
                ftp.rename(remote_target, archive_dir)
                result["archived_previous_target"] = archive_dir
            ftp.rename(remote_staging, remote_target)

            # 7. Switch `/app/firmware/current` pointer
            ftp.write_current_firmware_dir(remote_target)
            result["activated"] = True

            # 8. Reboot to load new manager/miner via /etc/init.d/start.sh
            if reboot:
                client.reboot()
                result["rebooted"] = True

            return result
    finally:
        pkg.cleanup()


def rollback_firmware(
    ip: str,
    cfg: AppConfig,
    *,
    target_version: str | None = None,
    reboot: bool = True,
    dry_run: bool = True,
    wait_safe_state: bool = False,
) -> dict[str, Any]:
    """Roll back `/app/firmware/current` to a prior installed version and reboot."""
    client = K10Client(
        ip,
        manager_port=cfg.api.manager_port,
        miner_ports=cfg.api.miner_ports,
        timeout=cfg.api.timeout,
        api_password=cfg.api.password,
    )
    state_info = check_write_state(client, wait=wait_safe_state)

    with K10FtpClient(ip, cfg.ftp) as ftp:
        live_current = ftp.read_current_firmware_dir()
        live_name = posixpath.basename(live_current)

        chosen_path: str | None = None
        if target_version:
            cleaned = target_version.strip().rstrip("/")
            if cleaned.startswith("/app/firmware/"):
                chosen_path = cleaned
            else:
                if "/" in cleaned or ".." in cleaned:
                    raise SafetyError(f"Invalid firmware version name: {target_version!r}")
                chosen_path = posixpath.join("/app/firmware", cleaned)
        else:
            # Find most recent backup whose `current_firmware` differs from live_current
            for b in list_backups(cfg, ip=ip):
                prev = str(b.get("current_firmware", "")).rstrip("/")
                if prev and prev != live_current:
                    chosen_path = prev
                    break

        if not chosen_path:
            raise FirmwareError(
                f"No rollback target found automatically (live={live_name}). "
                f"List installed versions with `k10ctl firmware list {ip}` and pass `--to <version>`."
            )

        if not ftp.exists(posixpath.join(chosen_path, "manager")):
            raise FirmwareError(
                f"Rollback target {chosen_path} does not contain a `manager` binary on {ip}."
            )

        result: dict[str, Any] = {
            "ip": ip,
            "dry_run": dry_run,
            "device_state": state_info.state.value,
            "from_firmware": live_current,
            "to_firmware": chosen_path,
            "reboot": reboot,
        }

        if dry_run:
            result["steps"] = [
                f"Backup {live_current} to ~/.k10ctl/backups/{ip}/<ts>/",
                f"Write /app/firmware/current -> {chosen_path}",
                *(["Send `reboot`"] if reboot else []),
            ]
            return result

        backup = create_backup(
            ip,
            cfg,
            note=f"pre-rollback from {live_name} to {posixpath.basename(chosen_path)}",
            client=client,
            ftp=ftp,
        )
        result["backup_dir"] = backup.backup_dir
        ftp.write_current_firmware_dir(chosen_path)
        result["rolled_back"] = True
        if reboot:
            client.reboot()
            result["rebooted"] = True
        return result
