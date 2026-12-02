"""Hard safety guards for K10 / CRS10 device mutations.

Enforces:
  1. Never send config/burn/firmware writes while `process` is `loading`,
     `checksum`, or `programming` (poll until `mining`/`stopping` first).
  2. Cap frequency writes by `freq_uplimit.csv` unless explicitly overridden
     with `--i-know-what-im-doing`.
  3. Enforce safe hardware parameter ranges (voltage, temps, current, fan RPM).
"""

from __future__ import annotations

import time
from collections.abc import Callable

from k10ctl.config import AlgoLimit
from k10ctl.configs import ValidationError
from k10ctl.protocol import K10Client, SafetyError
from k10ctl.telemetry import ManagerTelemetry, MinerState, parse_manager_telemetry

# Hardware bounds matching K10Tool FormMain.cs
VOLTAGE_MIN = 0.75
VOLTAGE_MAX = 1.20
BOARD_TEMP_MIN = 20
BOARD_TEMP_MAX = 110
PSU_TEMP_MIN = 20
PSU_TEMP_MAX = 100
CURRENT_MIN = 0
CURRENT_MAX = 180
TARGET_TEMP_MIN = 0
TARGET_TEMP_MAX = 90
FAN_RPM_MIN = 0
FAN_RPM_MAX = 10000
FREQ_ABS_MIN = 50
FREQ_ABS_MAX = 1000


class UnsafeStateError(SafetyError):
    """Raised when the miner is in a state that forbids writes."""


def check_write_state(
    client: K10Client,
    *,
    wait: bool = False,
    timeout: float = 900.0,
    poll_interval: float = 5.0,
    on_wait: Callable[[MinerState, str, float], None] | None = None,
) -> ManagerTelemetry:
    """Verify miner is in `mining` or `stopping` state before any write.

    If `wait=True`, polls `getMngStatus` until the device reaches a safe state
    or `timeout` seconds elapse.
    """
    start = time.monotonic()
    while True:
        raw = client.get_mng_status()
        mgr = parse_manager_telemetry(raw)
        if mgr.state.is_safe_for_writes:
            return mgr

        elapsed = time.monotonic() - start
        if not wait:
            raise UnsafeStateError(
                f"Refusing write to {client.ip}: device state is {mgr.state.value!r} "
                f"(raw process={mgr.process!r}). Wait until 'mining' or 'stopping' "
                f"(or pass --wait to poll automatically)."
            )
        if elapsed >= timeout:
            raise UnsafeStateError(
                f"Timed out after {int(elapsed)}s waiting for {client.ip} to leave "
                f"state {mgr.state.value!r} (raw={mgr.process!r})."
            )
        if on_wait:
            on_wait(mgr.state, mgr.process, elapsed)
        time.sleep(min(poll_interval, max(0.5, timeout - elapsed)))


def validate_frequency(
    freq_mhz: int,
    algo: str,
    limits: dict[str, AlgoLimit],
    *,
    force_override: bool = False,
) -> tuple[int, AlgoLimit | None]:
    """Validate requested frequency against `freq_uplimit.csv` / config limits."""
    if not (FREQ_ABS_MIN <= freq_mhz <= FREQ_ABS_MAX):
        raise ValidationError(
            f"Frequency {freq_mhz} MHz is outside absolute sanity range ({FREQ_ABS_MIN}..{FREQ_ABS_MAX} MHz)."
        )
    key = algo.strip().lower()
    limit = limits.get(key)
    if limit and limit.max_freq > 0 and freq_mhz > limit.max_freq:
        if not force_override:
            raise SafetyError(
                f"Requested frequency {freq_mhz} MHz exceeds freq_uplimit.csv cap of "
                f"{limit.max_freq} MHz for algo '{key}' (default {limit.default_freq} MHz). "
                f"Pass --i-know-what-im-doing to override."
            )
    return freq_mhz, limit


def validate_voltage(voltage: float) -> float:
    if not (VOLTAGE_MIN <= voltage <= VOLTAGE_MAX + 1e-5):
        raise ValidationError(
            f"Voltage {voltage:.2f} V out of safe range ({VOLTAGE_MIN:.2f}..{VOLTAGE_MAX:.2f} V)."
        )
    return round(voltage, 3)


def validate_fan_rpm(rpm: int) -> int:
    if not (FAN_RPM_MIN <= rpm <= FAN_RPM_MAX):
        raise ValidationError(f"Fan speed {rpm} RPM out of range ({FAN_RPM_MIN}..{FAN_RPM_MAX}).")
    return rpm


def validate_board_temp_limit(temp_c: int) -> int:
    if not (BOARD_TEMP_MIN <= temp_c <= BOARD_TEMP_MAX):
        raise ValidationError(
            f"Board temp limit {temp_c} C out of range ({BOARD_TEMP_MIN}..{BOARD_TEMP_MAX} C)."
        )
    return temp_c


def validate_psu_temp_limit(temp_c: int) -> int:
    if not (PSU_TEMP_MIN <= temp_c <= PSU_TEMP_MAX):
        raise ValidationError(
            f"PSU temp limit {temp_c} C out of range ({PSU_TEMP_MIN}..{PSU_TEMP_MAX} C)."
        )
    return temp_c


def validate_current_limit(amps: int) -> int:
    if not (CURRENT_MIN <= amps <= CURRENT_MAX):
        raise ValidationError(
            f"Current threshold {amps} A out of range ({CURRENT_MIN}..{CURRENT_MAX} A)."
        )
    return amps


def validate_target_temp(temp_c: int) -> int:
    if not (TARGET_TEMP_MIN <= temp_c <= TARGET_TEMP_MAX):
        raise ValidationError(
            f"Target temperature {temp_c} C out of range ({TARGET_TEMP_MIN}..{TARGET_TEMP_MAX} C)."
        )
    return temp_c
