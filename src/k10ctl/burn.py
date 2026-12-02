"""Algorithm bitstream image upload & burn orchestration (`programImgFile`).

Algorithm burns take 40–60 minutes on K10 hardware (`programming` state).
This module:
  - Validates local `.img` file
  - Enforces the write state guard (never starts during loading/checksum/programming)
  - Defaults to `dry_run=True` unless `--apply` is passed
  - Creates a pre-write backup before touching the device
  - Uploads `/app/image/<filename>` via FTP with progress callback
  - Triggers `programImgFile|/app/image/<filename>`
  - Polls `getPrgProgress` + `getMngStatus` cleanly with Ctrl-C cancel-safety
"""

from __future__ import annotations

import posixpath
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from k10ctl.backup import create_backup
from k10ctl.config import AppConfig
from k10ctl.ftp_client import K10FtpClient
from k10ctl.protocol import K10Client, ProtocolError
from k10ctl.safety import check_write_state
from k10ctl.telemetry import MinerState, parse_manager_telemetry

BURN_EXPECTATION_NOTE = (
    "Algorithm burn takes 40-60 minutes on K10 hardware. Do NOT cut power or push "
    "config/firmware commands while the miner is in `programming` state. Pressing "
    "Ctrl-C safely detaches local progress polling without interrupting the burn."
)


class BurnError(RuntimeError):
    """Raised when algorithm image upload or burning fails."""


def validate_image_path(img_path: Path | str) -> Path:
    path = Path(img_path).expanduser().resolve()
    if not path.is_file():
        raise BurnError(f"Algorithm image file not found: {path}")
    if path.suffix.lower() != ".img":
        raise BurnError(f"Expected a `.img` bitstream file, got: {path.name}")
    size = path.stat().st_size
    if size < 1024 * 1024:
        raise BurnError(
            f"Image file {path.name} is suspiciously small ({size:,} bytes); refusing burn."
        )
    return path


def list_remote_images(ip: str, cfg: AppConfig) -> dict[str, Any]:
    """List algorithm `.img` files currently stored in `/app/image/` on the miner."""
    with K10FtpClient(ip, cfg.ftp) as ftp:
        entries = ftp.list_dir("/app/image")
    images = []
    for entry in entries:
        if entry["type"] == "file" and entry["name"].lower().endswith(".img"):
            try:
                size_bytes = int(entry["size"])
            except ValueError:
                size_bytes = 0
            images.append(
                {
                    "name": entry["name"],
                    "path": posixpath.join("/app/image", entry["name"]),
                    "size_bytes": size_bytes,
                    "size_mb": round(size_bytes / (1024 * 1024), 2),
                    "mtime": entry["mtime"],
                }
            )
    images.sort(key=lambda x: x["name"])
    return {"ip": ip, "remote_dir": "/app/image", "images": images}


def burn_remote_image(
    ip: str,
    cfg: AppConfig,
    remote_name: str,
    *,
    dry_run: bool = True,
    wait_safe_state: bool = False,
    wait_completion: bool = True,
    poll_interval: float = 15.0,
    on_burn_tick: Callable[[dict[str, Any], float], None] | None = None,
) -> dict[str, Any]:
    """Start `programImgFile` for an image that is already uploaded in `/app/image/`."""
    clean = remote_name.strip()
    if clean.startswith("/app/image/"):
        clean = clean[len("/app/image/") :]
    if not clean or "/" in clean or ".." in clean or not clean.lower().endswith(".img"):
        raise BurnError(f"Invalid remote image name: {remote_name!r}")
    remote_path = posixpath.join("/app/image", clean)

    client = K10Client(
        ip,
        manager_port=cfg.api.manager_port,
        miner_ports=cfg.api.miner_ports,
        timeout=cfg.api.timeout,
        api_password=cfg.api.password,
    )
    state_info = check_write_state(client, wait=wait_safe_state)

    with K10FtpClient(ip, cfg.ftp) as ftp:
        rsize = ftp.size(remote_path)
        if rsize is None:
            raise BurnError(f"Remote image {remote_path} does not exist on {ip}.")

    result: dict[str, Any] = {
        "ip": ip,
        "dry_run": dry_run,
        "remote_path": remote_path,
        "size_bytes": rsize,
        "size_mb": round(rsize / (1024 * 1024), 2),
        "device_state": state_info.state.value,
        "note": BURN_EXPECTATION_NOTE,
        "steps": [
            f"Backup active configs on {ip} to ~/.k10ctl/backups/{ip}/<ts>/",
            f"Send `stop` to {ip}:5511",
            f"Send `programImgFile|{remote_path}` (already on device, {rsize:,} bytes)",
            "Poll `getPrgProgress` until complete (40-60 min)",
        ],
    }
    if dry_run:
        return result

    backup = create_backup(ip, cfg, note=f"pre-algo-burn-remote {clean}", client=client)
    result["backup_dir"] = backup.backup_dir
    client.stop()
    client.program_img_file(remote_path)
    result["burn_started"] = True

    if wait_completion:
        try:
            result["final_progress"] = poll_burn_progress(
                client, poll_interval=poll_interval, on_tick=on_burn_tick
            )
        except KeyboardInterrupt:
            result["detached"] = True
            result["resume_command"] = f"k10ctl algo progress {ip} --watch"
    else:
        result["detached"] = True
        result["resume_command"] = f"k10ctl algo progress {ip} --watch"
    return result


def get_burn_progress(client: K10Client) -> dict[str, Any]:
    """Read-only poll of `getPrgProgress` and `getMngStatus.process`."""
    progress = client.get_prg_progress()
    raw = client.get_mng_status()
    mgr = parse_manager_telemetry(raw)
    return {
        "ip": client.ip,
        "progress": progress,
        "process": mgr.process,
        "state": mgr.state.value,
        "algo": mgr.algo,
        "error": mgr.error,
        "img_version": mgr.img_version,
    }


def poll_burn_progress(
    client: K10Client,
    *,
    poll_interval: float = 15.0,
    timeout: float = 4800.0,  # 80 min hard ceiling
    on_tick: Callable[[dict[str, Any], float], None] | None = None,
) -> dict[str, Any]:
    """Poll `getPrgProgress` until 100% or state exits `programming`. Cancel-safe."""
    start = time.monotonic()
    last_snapshot: dict[str, Any] = {}
    saw_programming = False
    while True:
        elapsed = time.monotonic() - start
        try:
            snap = get_burn_progress(client)
            last_snapshot = snap
            if snap["state"] == MinerState.PROGRAMMING.value or snap["progress"] >= 0:
                saw_programming = True
            if on_tick:
                on_tick(snap, elapsed)
            if snap["progress"] >= 100:
                snap["completed"] = True
                snap["elapsed_seconds"] = round(elapsed, 1)
                return snap
            if saw_programming and snap["state"] in (MinerState.MINING.value, MinerState.STOPPING.value) and snap["progress"] < 0:
                snap["completed"] = True
                snap["elapsed_seconds"] = round(elapsed, 1)
                return snap
        except ProtocolError as exc:
            if on_tick:
                on_tick({"ip": client.ip, "progress": -1, "state": "unreachable", "error": str(exc)}, elapsed)

        if elapsed >= timeout:
            last_snapshot["completed"] = False
            last_snapshot["timed_out"] = True
            last_snapshot["elapsed_seconds"] = round(elapsed, 1)
            return last_snapshot
        time.sleep(poll_interval)


def burn_algorithm_image(
    ip: str,
    cfg: AppConfig,
    img_path: Path | str,
    *,
    dry_run: bool = True,
    wait_safe_state: bool = False,
    wait_completion: bool = True,
    poll_interval: float = 15.0,
    on_upload_progress: Callable[[int, int], None] | None = None,
    on_burn_tick: Callable[[dict[str, Any], float], None] | None = None,
) -> dict[str, Any]:
    """Upload `.img` to `/app/image/` and start `programImgFile`."""
    local_img = validate_image_path(img_path)
    size_bytes = local_img.stat().st_size
    remote_path = posixpath.join("/app/image", local_img.name)

    client = K10Client(
        ip,
        manager_port=cfg.api.manager_port,
        miner_ports=cfg.api.miner_ports,
        timeout=cfg.api.timeout,
        api_password=cfg.api.password,
    )

    state_info = check_write_state(client, wait=wait_safe_state)

    result: dict[str, Any] = {
        "ip": ip,
        "dry_run": dry_run,
        "local_image": str(local_img),
        "size_bytes": size_bytes,
        "size_mb": round(size_bytes / (1024 * 1024), 2),
        "remote_path": remote_path,
        "device_state": state_info.state.value,
        "note": BURN_EXPECTATION_NOTE,
        "steps": [
            f"Backup active configs on {ip} to ~/.k10ctl/backups/{ip}/<ts>/",
            f"Send `stop` to {ip}:5511",
            f"FTP upload {local_img.name} ({size_bytes:,} bytes) -> {remote_path}",
            f"Verify remote file size == {size_bytes}",
            f"Send `programImgFile|{remote_path}`",
            "Poll `getPrgProgress` until complete (40-60 min)",
        ],
    }

    if dry_run:
        return result

    with K10FtpClient(ip, cfg.ftp) as ftp:
        backup = create_backup(
            ip,
            cfg,
            note=f"pre-algo-burn {local_img.name}",
            client=client,
            ftp=ftp,
        )
        result["backup_dir"] = backup.backup_dir

        client.stop()
        ftp.mkdir_p("/app/image")
        ftp.upload_file(local_img, remote_path, progress=on_upload_progress)
        remote_size = ftp.size(remote_path)
        if remote_size is not None and remote_size != size_bytes:
            raise BurnError(
                f"Uploaded image size mismatch for {remote_path}: expected {size_bytes}, got {remote_size}."
            )

    client.program_img_file(remote_path)
    result["burn_started"] = True

    if wait_completion:
        try:
            final = poll_burn_progress(
                client,
                poll_interval=poll_interval,
                on_tick=on_burn_tick,
            )
            result["final_progress"] = final
        except KeyboardInterrupt:
            result["detached"] = True
            result["resume_command"] = f"k10ctl algo progress {ip} --watch"
    else:
        result["detached"] = True
        result["resume_command"] = f"k10ctl algo progress {ip} --watch"

    return result
