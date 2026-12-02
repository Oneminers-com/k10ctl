"""Wire protocol client for SuperScalar K10 / Clouder CRS10 miners.

Replicates the exact wire quirks of K10Tool (`Miner_Utility.SendApi`):
  - One ASCII command per TCP connection
  - 10 ms gap between send and recv
  - Read up to 1 MiB, trim after the first balanced `{...}`
  - Optional AES-128-CBC zero-IV layer when `api_password` is configured
  - `set*` commands echo the applied value in `result`; mismatch = error
"""

from __future__ import annotations

import json
import re
import socket
import time
from typing import Any

from k10ctl.aes import aes_decrypt, aes_encrypt

DEFAULT_MANAGER_PORT = 5511
DEFAULT_MINER_PORTS = (5512, 5513, 5514)
DEFAULT_UDP_PORT = 5510
SEND_RECV_GAP_SEC = 0.010  # 10 ms per Miner_Utility.SendApi
MAX_RECV_BYTES = 1 << 20   # 1 MiB

# Strict whitelist for optional read-only systemcmd usage (never writes).
_ALLOWED_READONLY_SYSCMD = re.compile(
    r"^(ls(?:\s+-[la1h]+)?|cat)\s+/app(?:/[A-Za-z0-9._-]+)*/?$"
)


class ProtocolError(RuntimeError):
    """Base error for K10 protocol communication issues."""


class ConnectionFailedError(ProtocolError):
    """Raised when TCP connection or I/O fails."""


class InvalidResponseError(ProtocolError):
    """Raised when device returns malformed or non-JSON response."""


class CommandRejectedError(ProtocolError):
    """Raised when a device command returns failure or mismatched echo."""


class SafetyError(ProtocolError):
    """Raised when an operation violates a hard safety invariant."""


def trim_balanced_json(text: str) -> str:
    """Extract the first balanced `{...}` object (mirrors CheckJosonFormat, string-aware)."""
    start = text.find("{")
    if start == -1:
        return text.strip()
    depth = 0
    in_string = False
    escape = False
    for idx in range(start, len(text)):
        ch = text[idx]
        if in_string:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[start : idx + 1]
    # Fallback to raw brace counting if string was unterminated
    depth = 0
    for idx in range(start, len(text)):
        ch = text[idx]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[start : idx + 1]
    return text[start:].strip()


def _values_match(requested: str, echoed: str) -> bool:
    """Compare requested value against device `result` echo."""
    req = requested.strip().lower()
    got = echoed.strip().lower()
    if req == got:
        return True
    try:
        return abs(float(req) - float(got)) < 1e-4
    except ValueError:
        return False


class K10Client:
    """One-shot TCP JSON client for a K10 / CRS10 miner."""

    def __init__(
        self,
        ip: str,
        *,
        manager_port: int = DEFAULT_MANAGER_PORT,
        miner_ports: tuple[int, ...] = DEFAULT_MINER_PORTS,
        timeout: float = 2.5,
        api_password: str = "",
        send_recv_gap: float = SEND_RECV_GAP_SEC,
    ) -> None:
        self.ip = ip
        self.manager_port = manager_port
        self.miner_ports = miner_ports
        self.timeout = timeout
        self.api_password = api_password
        self.send_recv_gap = send_recv_gap

    def send_raw(self, command: str, port: int | None = None) -> str:
        """Send one ASCII command on a fresh TCP connection and return trimmed JSON text."""
        if not command:
            raise ProtocolError("Refusing to send empty API command.")
        target_port = self.manager_port if port is None else port
        payload = (
            aes_encrypt(command, self.api_password)
            if self.api_password
            else command.encode("utf-8")
        )
        chunks: list[bytes] = []
        total = 0
        try:
            with socket.create_connection((self.ip, target_port), timeout=self.timeout) as sock:
                sock.settimeout(self.timeout)
                sock.sendall(payload)
                if self.send_recv_gap > 0:
                    time.sleep(self.send_recv_gap)
                while total < MAX_RECV_BYTES:
                    try:
                        chunk = sock.recv(min(65536, MAX_RECV_BYTES - total))
                    except socket.timeout:
                        if chunks:
                            break
                        raise
                    if not chunk:
                        break
                    chunks.append(chunk)
                    total += len(chunk)
                    # Stop early once a complete JSON object has arrived in plaintext mode
                    if not self.api_password:
                        so_far = b"".join(chunks).decode("utf-8", errors="replace")
                        trimmed = trim_balanced_json(so_far)
                        if trimmed.startswith("{") and trimmed.endswith("}"):
                            try:
                                json.loads(trimmed)
                                break
                            except json.JSONDecodeError:
                                pass
        except OSError as exc:
            raise ConnectionFailedError(
                f"TCP {self.ip}:{target_port} ({command.split('|')[0]}) failed: {exc}"
            ) from exc

        raw_bytes = b"".join(chunks)
        if not raw_bytes:
            raise InvalidResponseError(
                f"Empty response from {self.ip}:{target_port} for {command.split('|')[0]}"
            )
        decoded = (
            aes_decrypt(raw_bytes, self.api_password)
            if self.api_password
            else raw_bytes.decode("utf-8", errors="replace")
        )
        return trim_balanced_json(decoded)

    def send_json(self, command: str, port: int | None = None) -> dict[str, Any]:
        """Send command and parse JSON object response."""
        text = self.send_raw(command, port=port)
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError as exc:
            raise InvalidResponseError(
                f"Invalid JSON from {self.ip}:{port or self.manager_port}: {text[:240]!r}"
            ) from exc
        if not isinstance(parsed, dict):
            raise InvalidResponseError(
                f"Expected JSON object from {self.ip}, got {type(parsed).__name__}"
            )
        return parsed

    # ---- Read-only manager & miner queries ----

    def get_mng_status(self) -> dict[str, Any]:
        return self.send_json("getMngStatus", port=self.manager_port)

    def get_miner_status(self, port: int) -> dict[str, Any]:
        return self.send_json("getMinerStatus", port=port)

    def get_prg_progress(self) -> int:
        resp = self.send_json("getPrgProgress")
        val = resp.get("progress", -1)
        try:
            return int(val)
        except (TypeError, ValueError):
            return -1

    def get_auto_adjust_mode(self) -> int | None:
        resp = self.send_json("get190AutoAdjustMode")
        val = resp.get("result")
        if val is None or val == "":
            return None
        try:
            return int(val)
        except (TypeError, ValueError):
            return None

    def get_init_freq(self) -> str:
        resp = self.send_json("get190InitFreq")
        return str(resp.get("result", ""))

    def get_auto_adj_init_freq(self) -> str:
        resp = self.send_json("get190AutoAdjInitFreq")
        return str(resp.get("result", ""))

    def readonly_syscmd(self, cmd: str) -> str:
        """Execute ONLY strictly whitelisted read-only `ls`/`cat` under `/app`."""
        cleaned = cmd.strip()
        if not _ALLOWED_READONLY_SYSCMD.match(cleaned) or ".." in cleaned:
            raise SafetyError(
                f"Blocked systemcmd {cmd!r}: only read-only `ls`/`cat` under /app is permitted."
            )
        resp = self.send_json(f"systemcmd|{cleaned}")
        return str(resp.get("result", ""))

    # ---- Parameter setters (verify echoed `result`) ----

    def set_parameter(self, name: str, value: str | None = None, *, verify_echo: bool = True) -> str:
        cmd = f"{name}|{value}" if value is not None else name
        resp = self.send_json(cmd)
        if "result" not in resp:
            raise CommandRejectedError(f"{name} returned no 'result' field: {resp}")
        echoed = str(resp["result"])
        if verify_echo and value is not None:
            if not _values_match(value, echoed):
                raise CommandRejectedError(
                    f"{name} rejected value {value!r} (device echoed {echoed!r})"
                )
        return echoed

    def _expect_bool_result(self, command: str, key: str = "result") -> bool:
        resp = self.send_json(command)
        val = resp.get(key)
        if isinstance(val, bool):
            ok = val
        elif val is not None:
            ok = str(val).strip().lower() == "true"
        else:
            ok = False
        if not ok:
            raise CommandRejectedError(f"Command {command!r} returned {resp}")
        return True

    # ---- Control & operational commands ----

    def start(self) -> bool:
        """Start/restart mining (`restart` on manager API)."""
        return self._expect_bool_result("restart", "result")

    def stop(self) -> bool:
        """Stop mining (`stop` on manager API)."""
        return self._expect_bool_result("stop", "result")

    def reboot(self) -> bool:
        """Reboot the Raspberry Pi control board."""
        return self._expect_bool_result("reboot", "result")

    def led_on(self) -> bool:
        return self._expect_bool_result("ledCrtl", "result")

    def led_off(self) -> bool:
        return self._expect_bool_result("ledClose", "result")

    def allow_load_image(self) -> bool:
        return self._expect_bool_result("loadImage", "loadimage")

    def forbid_load_image(self) -> bool:
        return self._expect_bool_result("notLoadImage", "notloadimage")

    def check_algo_crc(self) -> bool:
        return self._expect_bool_result("checkAlgoCrcValue", "checkalgocrcvalue")

    def check_golden_crc(self) -> bool:
        return self._expect_bool_result("checkGoldenCrcValue", "checkgoldencrcvalue")

    def update_chip_num(self) -> bool:
        return self._expect_bool_result("updateChipNum", "result")

    def program_img_file(self, remote_path: str) -> bool:
        if not remote_path.startswith("/app/image/"):
            raise SafetyError(f"Algorithm image path must be under /app/image/: {remote_path}")
        return self._expect_bool_result(f"programImgFile|{remote_path}", "result")

    def set_fan_speed(self, rpm: int) -> str:
        return self.set_parameter("setFanSpeed", str(rpm), verify_echo=True)

    def set_auto_fan_speed(self) -> str:
        return self.set_parameter("setAutoFanSpeed", "true", verify_echo=True)

    def set_voltage(self, voltage: float) -> str:
        return self.set_parameter("setVoltage", f"{voltage:.2f}", verify_echo=True)

    def set_init_freq(self, mhz: int) -> str:
        return self.set_parameter("set190InitFreq", str(mhz), verify_echo=True)

    def set_auto_adj_freq(self, mhz: int) -> str:
        return self.set_parameter("set190AutoAdjAllInitFreq", str(mhz), verify_echo=True)

    def unset_auto_adjust_mode(self, mhz: int) -> str:
        return self.set_parameter("unset190AutoAdjustMode", str(mhz), verify_echo=True)

    def save_mids_freq(self) -> str:
        return self.set_parameter("saveMidsFreq", None, verify_echo=False)

    def set_board_temp_threshold(self, celsius: int) -> str:
        return self.set_parameter("setBoardTmpThreshold", str(celsius), verify_echo=False)

    def set_psu_temp_threshold(self, celsius: int) -> str:
        return self.set_parameter("setPwrTmpThreshold", str(celsius), verify_echo=False)

    def set_current_threshold(self, amps: int) -> str:
        return self.set_parameter("setCurThreshold", str(amps), verify_echo=False)

    def set_adj_temp(self, celsius: int) -> str:
        return self.set_parameter("setAdjTemper", str(celsius), verify_echo=False)

    def set_max_hash_error(self, value: int) -> str:
        return self.set_parameter("setMaxHashError", str(value), verify_echo=False)

    def set_pool_algo(self, algo: str) -> str:
        """Slot 0 of setPool: sets active algorithm (`setPool|0,<algo>`)."""
        return self.set_parameter("setPool", f"0,{algo}", verify_echo=True)

    def set_pool_slot(self, slot: int, url: str, user: str, params: str) -> str:
        """Slots 1..3 of setPool: `setPool|<slot>,<url>,<user>,<params>`."""
        if slot not in (1, 2, 3):
            raise ValueError(f"Pool slot must be 1, 2, or 3 (got {slot})")
        val = f"{slot},{url},{user},{params}"
        return self.set_parameter("setPool", val, verify_echo=True)

    def set_network(self, new_ip: str, gateway: str, netmask: str, dns: str | None = None) -> bool:
        spec = f"{new_ip}/{gateway}/{netmask}" + (f"/{dns}" if dns else "")
        return self._expect_bool_result(f"setNetwork|{spec}", "result")

    def modify_remark(self, remark: str) -> bool:
        text = remark if (not remark or remark.endswith(";")) else f"{remark};"
        return self._expect_bool_result(f"ModifyRemark|{text}", "result")

    def append_remark(self, remark: str) -> bool:
        text = remark if remark.endswith(";") else f"{remark};"
        return self._expect_bool_result(f"AppendRemark|{text}", "result")
