"""FTP file transfer client for SuperScalar K10 / Clouder CRS10 control board."""

from __future__ import annotations

import ftplib
import io
import posixpath
from collections.abc import Callable
from pathlib import Path

from k10ctl.config import FtpConfig

ProgressCallback = Callable[[int, int], None]


class FtpError(RuntimeError):
    """Raised when an FTP transfer or directory operation fails."""


class K10FtpClient:
    """Context-managed FTP client with passive-mode transfers and helpers."""

    def __init__(self, ip: str, ftp_cfg: FtpConfig) -> None:
        self.ip = ip
        self.ftp_cfg = ftp_cfg
        self._ftp: ftplib.FTP | None = None

    def connect(self) -> "K10FtpClient":
        user, password = self.ftp_cfg.require_credentials()
        ftp = ftplib.FTP()
        try:
            ftp.connect(self.ip, self.ftp_cfg.port, timeout=self.ftp_cfg.timeout)
            ftp.login(user, password)
            ftp.set_pasv(True)
        except Exception as exc:
            try:
                ftp.close()
            except Exception:
                pass
            raise FtpError(f"FTP connect/login to {self.ip}:{self.ftp_cfg.port} failed: {exc}") from exc
        self._ftp = ftp
        return self

    def close(self) -> None:
        if self._ftp is not None:
            try:
                self._ftp.quit()
            except Exception:
                try:
                    self._ftp.close()
                except Exception:
                    pass
            self._ftp = None

    def __enter__(self) -> "K10FtpClient":
        return self.connect()

    def __exit__(self, *_exc: object) -> None:
        self.close()

    @property
    def ftp(self) -> ftplib.FTP:
        if self._ftp is None:
            raise FtpError("FTP client is not connected.")
        return self._ftp

    def read_bytes(self, remote_path: str) -> bytes:
        buf = io.BytesIO()
        try:
            self.ftp.retrbinary(f"RETR {remote_path}", buf.write)
        except Exception as exc:
            raise FtpError(f"FTP RETR {remote_path} failed: {exc}") from exc
        return buf.getvalue()

    def read_text(self, remote_path: str) -> str:
        return self.read_bytes(remote_path).decode("utf-8", errors="replace")

    def write_bytes(
        self,
        remote_path: str,
        data: bytes,
        *,
        progress: ProgressCallback | None = None,
    ) -> None:
        total = len(data)
        sent = 0
        stream = io.BytesIO(data)

        def _cb(block: bytes) -> None:
            nonlocal sent
            sent += len(block)
            if progress:
                progress(sent, total)

        try:
            self.ftp.storbinary(f"STOR {remote_path}", stream, blocksize=32768, callback=_cb)
        except Exception as exc:
            raise FtpError(f"FTP STOR {remote_path} failed: {exc}") from exc

    def write_text(self, remote_path: str, text: str) -> None:
        self.write_bytes(remote_path, text.encode("utf-8"))

    def upload_file(
        self,
        local_path: Path,
        remote_path: str,
        *,
        progress: ProgressCallback | None = None,
    ) -> int:
        total = local_path.stat().st_size
        sent = 0

        def _cb(block: bytes) -> None:
            nonlocal sent
            sent += len(block)
            if progress:
                progress(sent, total)

        try:
            with local_path.open("rb") as fh:
                self.ftp.storbinary(f"STOR {remote_path}", fh, blocksize=65536, callback=_cb)
        except Exception as exc:
            raise FtpError(f"FTP upload {local_path} -> {remote_path} failed: {exc}") from exc
        return total

    def download_file(self, remote_path: str, local_path: Path) -> int:
        local_path.parent.mkdir(parents=True, exist_ok=True)
        written = 0
        try:
            with local_path.open("wb") as fh:
                def _write(chunk: bytes) -> None:
                    nonlocal written
                    fh.write(chunk)
                    written += len(chunk)

                self.ftp.retrbinary(f"RETR {remote_path}", _write)
        except Exception as exc:
            raise FtpError(f"FTP download {remote_path} -> {local_path} failed: {exc}") from exc
        return written

    def list_dir(self, remote_dir: str) -> list[dict[str, str]]:
        """Parse Unix-style LIST output into dicts with name, type, size, raw."""
        lines: list[str] = []
        try:
            self.ftp.retrlines(f"LIST {remote_dir}", lines.append)
        except Exception as exc:
            raise FtpError(f"FTP LIST {remote_dir} failed: {exc}") from exc
        entries: list[dict[str, str]] = []
        for line in lines:
            parts = line.split(None, 8)
            if len(parts) < 9:
                continue
            perms, _, _, _, size, month, day, time_or_year, name = parts
            if name in (".", ".."):
                continue
            kind = "dir" if perms.startswith("d") else ("link" if perms.startswith("l") else "file")
            entries.append(
                {
                    "name": name,
                    "type": kind,
                    "size": size,
                    "perms": perms,
                    "mtime": f"{month} {day} {time_or_year}",
                }
            )
        return entries

    def exists(self, remote_path: str) -> bool:
        try:
            if self.size(remote_path) is not None:
                return True
        except FtpError:
            pass
        try:
            self.ftp.cwd(remote_path)
            self.ftp.cwd("/app")
            return True
        except Exception:
            return False

    def size(self, remote_path: str) -> int | None:
        try:
            self.ftp.voidcmd("TYPE I")
            return self.ftp.size(remote_path)
        except Exception:
            return None

    def mkdir_p(self, remote_dir: str) -> None:
        parts = [p for p in remote_dir.strip("/").split("/") if p]
        cur = ""
        for part in parts:
            cur = f"{cur}/{part}"
            try:
                self.ftp.mkd(cur)
            except ftplib.error_perm:
                pass

    def rename(self, src: str, dst: str) -> None:
        try:
            self.ftp.rename(src, dst)
        except Exception as exc:
            raise FtpError(f"FTP rename {src} -> {dst} failed: {exc}") from exc

    def delete(self, remote_path: str) -> None:
        try:
            self.ftp.delete(remote_path)
        except Exception as exc:
            raise FtpError(f"FTP delete {remote_path} failed: {exc}") from exc

    def read_current_firmware_dir(self) -> str:
        """Read `/app/firmware/current` and normalize the firmware path."""
        raw = self.read_text("/app/firmware/current").strip()
        if not raw:
            raise FtpError("/app/firmware/current is empty.")
        if not raw.startswith("/"):
            raw = posixpath.join("/app/firmware", raw)
        return raw.rstrip("/")

    def write_current_firmware_dir(self, fw_dir: str) -> None:
        normalized = fw_dir.rstrip("/")
        if not normalized.startswith("/app/firmware/"):
            raise FtpError(f"Refusing to write non-firmware path to current: {normalized}")
        self.write_text("/app/firmware/current", normalized + "\n")
