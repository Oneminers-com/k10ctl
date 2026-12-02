"""Optional AES-128-CBC (zero IV, zero padding) layer matching AESEncryption.cs.

Disabled by default; only activated when `api.password` is non-empty (i.e. if
`setApiPassword` was enabled on the control board). Uses macOS's built-in
`openssl` CLI so zero third-party Python dependencies are required.
"""

from __future__ import annotations

import shutil
import subprocess

ZERO_IV_HEX = "00" * 16


class AesError(RuntimeError):
    """Raised when AES API encryption/decryption fails."""


def _key_hex(password: str) -> str:
    raw = password.encode("ascii", errors="strict")[:16]
    padded = raw.ljust(16, b"\x00")
    return padded.hex()


def _pad_zeros(data: bytes, block_size: int = 16) -> bytes:
    rem = len(data) % block_size
    if rem == 0 and len(data) > 0:
        return data
    return data + b"\x00" * (block_size - rem)


def _run_openssl(args: list[str], payload: bytes) -> bytes:
    openssl_bin = shutil.which("openssl")
    if not openssl_bin:
        raise AesError("`openssl` binary not found; cannot use AES API encryption layer.")
    proc = subprocess.run(
        [openssl_bin, *args],
        input=payload,
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise AesError(f"openssl failed (rc={proc.returncode}): {err}")
    return proc.stdout


def aes_encrypt(text: str, password: str) -> bytes:
    """Encrypt an ASCII API command using AES-128-CBC, zero IV, zero padding."""
    raw = text.encode("ascii")
    padded = _pad_zeros(raw, 16)
    return _run_openssl(
        ["enc", "-aes-128-cbc", "-nopad", "-K", _key_hex(password), "-iv", ZERO_IV_HEX],
        padded,
    )


def aes_decrypt(ciphertext: bytes, password: str) -> str:
    """Decrypt an AES-128-CBC zero-IV response and strip trailing NUL padding."""
    # Trim any non-block-aligned trailing bytes safely
    usable = len(ciphertext) - (len(ciphertext) % 16)
    if usable == 0:
        return ""
    plain = _run_openssl(
        ["enc", "-d", "-aes-128-cbc", "-nopad", "-K", _key_hex(password), "-iv", ZERO_IV_HEX],
        ciphertext[:usable],
    )
    return plain.rstrip(b"\x00").decode("utf-8", errors="replace")
