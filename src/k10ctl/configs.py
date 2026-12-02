"""Parsers, validators, and serializers for K10 device config CSV files.

Handles:
  - `global.csv`       (pools, pool_idx, algo, retries, timeout, max_reject, max_temp, debug, log, load_image)
  - `setconfig.csv`    (Set_Fanspeed, Set_Voltage, SetBoardTmp, Set_PwrTmp, Set_i_limit, Set_temper_target, ...)
  - `freq_uplimit.csv` (3-column or 4-column per-algo frequency & voltage limits)
"""

from __future__ import annotations

import re
import shlex
from dataclasses import asdict, dataclass, field
from typing import Any

from k10ctl.config import AlgoLimit

VALID_POOL_SCHEMES = ("stratum+tcp://", "stratum+ssl://", "stratum2+tcp://", "stratum2+ssl://", "tcp://", "ssl://")
_HOST_PORT_RE = re.compile(r"^[A-Za-z0-9._-]+:\d{1,5}$")


class ValidationError(ValueError):
    """Raised when a pool, frequency, or hardware config value is invalid."""


@dataclass
class PoolEntry:
    url: str
    user: str
    extra_args: str = ""
    raw_args: str = ""

    @property
    def wallet(self) -> str:
        if "." in self.user:
            return self.user.split(".", 1)[0]
        if "#" in self.user:
            return self.user.split("#", 1)[0]
        return self.user

    @property
    def worker(self) -> str:
        if "." in self.user:
            return self.user.split(".", 1)[1]
        if "#" in self.user:
            return self.user.split("#", 1)[1]
        return ""

    @property
    def password(self) -> str:
        try:
            tokens = shlex.split(self.extra_args)
        except ValueError:
            tokens = self.extra_args.split()
        for i, tok in enumerate(tokens):
            if tok == "-p" and i + 1 < len(tokens):
                return tokens[i + 1]
        return "x"

    def to_cli_args(self) -> str:
        if self.raw_args and not self.url:
            return self.raw_args
        parts = [f"-o {self.url}", f"-u {self.user}"]
        if self.extra_args.strip():
            parts.append(self.extra_args.strip())
        return " ".join(parts)

    def to_dict(self) -> dict[str, Any]:
        return {
            "url": self.url,
            "user": self.user,
            "wallet": self.wallet,
            "worker": self.worker,
            "password": self.password,
            "extra_args": self.extra_args,
            "raw_args": self.to_cli_args(),
        }


def parse_pool_args(raw: str) -> PoolEntry:
    """Parse a raw miner CLI pool string (`-o ... -u ... -p x ...`)."""
    url = ""
    user = ""
    extras: list[str] = []
    try:
        tokens = shlex.split(raw)
    except ValueError:
        tokens = raw.split()
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok == "-o" and i + 1 < len(tokens):
            url = tokens[i + 1]
            i += 2
        elif tok == "-u" and i + 1 < len(tokens):
            user = tokens[i + 1]
            i += 2
        else:
            extras.append(tok)
            i += 1
    return PoolEntry(url=url, user=user, extra_args=" ".join(extras), raw_args=raw)


def validate_pool_entry(url: str, user: str) -> list[str]:
    """Validate stratum URL and wallet/worker; returns non-fatal warnings."""
    warnings: list[str] = []
    u = url.strip()
    if not u:
        raise ValidationError("Pool URL cannot be empty.")
    if any(u.startswith(s) for s in VALID_POOL_SCHEMES):
        host_port = u.split("://", 1)[1].split("/", 1)[0]
    else:
        host_port = u
        warnings.append(
            f"Pool URL {u!r} has no stratum+tcp:// prefix; double-check whether the miner expects a scheme."
        )
    if not _HOST_PORT_RE.match(host_port):
        raise ValidationError(
            f"Invalid pool host:port {host_port!r} in URL {url!r} (expected e.g. stratum+tcp://pool.example.com:4002)."
        )
    port = int(host_port.rsplit(":", 1)[1])
    if not (1 <= port <= 65535):
        raise ValidationError(f"Pool port {port} out of range (1-65535).")

    usr = user.strip()
    if not usr or any(ch.isspace() for ch in usr):
        raise ValidationError(f"Invalid wallet/worker string {user!r}.")
    if "." not in usr and "#" not in usr:
        warnings.append(
            f"User {usr!r} has no explicit worker suffix (.worker); K10Tool normally appends `.001` or IP suffix."
        )
    return warnings


@dataclass
class GlobalCsvRow:
    key: str
    value_type: str
    value: str
    flag: str = "0"


@dataclass
class GlobalCsv:
    rows: list[GlobalCsvRow] = field(default_factory=list)

    @classmethod
    def parse(cls, text: str) -> "GlobalCsv":
        rows: list[GlobalCsvRow] = []
        for raw_line in text.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            # Format: key,type,value,flag (value itself may theoretically contain commas, so split carefully)
            first_two = line.split(",", 2)
            if len(first_two) < 3:
                continue
            key, vtype, rest = first_two
            if "," in rest:
                value, flag = rest.rsplit(",", 1)
            else:
                value, flag = rest, "0"
            rows.append(
                GlobalCsvRow(
                    key=key.strip(),
                    value_type=vtype.strip(),
                    value=value.strip(),
                    flag=flag.strip(),
                )
            )
        return cls(rows=rows)

    def serialize(self) -> str:
        lines = [f"{r.key},{r.value_type},{r.value},{r.flag}" for r in self.rows]
        return "\n".join(lines) + "\n"

    @property
    def pools(self) -> list[PoolEntry]:
        return [parse_pool_args(r.value) for r in self.rows if r.key == "pool"]

    def get(self, key: str, default: str | None = None) -> str | None:
        for r in self.rows:
            if r.key == key:
                return r.value
        return default

    def set_scalar(self, key: str, value: str, value_type: str = "string") -> None:
        for r in self.rows:
            if r.key == key:
                r.value = str(value)
                return
        self.rows.append(GlobalCsvRow(key=key, value_type=value_type, value=str(value), flag="0"))

    def set_pools(self, entries: list[PoolEntry]) -> None:
        non_pool = [r for r in self.rows if r.key != "pool"]
        pool_rows = [
            GlobalCsvRow(key="pool", value_type="string", value=e.to_cli_args(), flag="0")
            for e in entries
        ]
        self.rows = pool_rows + non_pool

    def to_dict(self) -> dict[str, Any]:
        return {
            "algo": self.get("algo", ""),
            "pool_idx": int(self.get("pool_idx", "0") or 0),
            "pools": [p.to_dict() for p in self.pools],
            "retries": int(self.get("retries", "0") or 0),
            "timeout": int(self.get("timeout", "0") or 0),
            "max_reject": int(self.get("max_reject", "0") or 0),
            "max_temp": int(self.get("max_temp", "0") or 0),
            "debug": (self.get("debug", "FALSE") or "").upper() == "TRUE",
            "log": (self.get("log", "FALSE") or "").upper() == "TRUE",
            "load_image": (self.get("load_image", "FALSE") or "").upper() == "TRUE",
        }


@dataclass
class SetConfigCsv:
    entries: dict[str, str] = field(default_factory=dict)
    order: list[str] = field(default_factory=list)

    @classmethod
    def parse(cls, text: str) -> "SetConfigCsv":
        entries: dict[str, str] = {}
        order: list[str] = []
        for raw_line in text.splitlines():
            line = raw_line.strip()
            if not line or ":" not in line:
                continue
            k, v = line.split(":", 1)
            key = k.strip()
            val = v.strip()
            if key not in entries:
                order.append(key)
            entries[key] = val
        return cls(entries=entries, order=order)

    def get(self, key: str, default: str | None = None) -> str | None:
        return self.entries.get(key, default)

    def set(self, key: str, value: str) -> None:
        if key not in self.entries:
            self.order.append(key)
        self.entries[key] = str(value)

    def serialize(self) -> str:
        lines = []
        for k in self.order:
            sep = ":" if k == "ignoreI2c1" else ": "
            lines.append(f"{k}{sep}{self.entries[k]}")
        return "\n".join(lines) + "\n"

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for k in self.order:
            v = self.entries[k]
            try:
                out[k] = float(v) if "." in v else int(v)
            except ValueError:
                out[k] = v
        return out


def parse_freq_uplimit_csv(text: str) -> dict[str, AlgoLimit]:
    """Parse 3-column (`algo,max,default`) or 4-column (`algo,max,default,voltage`) CSV."""
    limits: dict[str, AlgoLimit] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 3:
            continue
        algo = parts[0].lower()
        try:
            max_freq = int(float(parts[1]))
            default_freq = int(float(parts[2]))
            default_voltage = float(parts[3]) if len(parts) >= 4 and parts[3] else None
        except ValueError:
            continue
        limits[algo] = AlgoLimit(
            algo=algo,
            max_freq=max_freq,
            default_freq=default_freq,
            default_voltage=default_voltage,
        )
    return limits


def merge_algo_limits(
    config_limits: dict[str, AlgoLimit],
    device_limits: dict[str, AlgoLimit] | None = None,
) -> dict[str, AlgoLimit]:
    """Merge config limits with live device `freq_uplimit.csv` (device values take precedence)."""
    merged = dict(config_limits)
    if device_limits:
        for algo, dev_lim in device_limits.items():
            base = merged.get(algo)
            merged[algo] = AlgoLimit(
                algo=algo,
                max_freq=dev_lim.max_freq,
                default_freq=dev_lim.default_freq,
                default_voltage=(
                    dev_lim.default_voltage
                    if dev_lim.default_voltage is not None
                    else (base.default_voltage if base else None)
                ),
            )
    return merged


def limits_to_dict(limits: dict[str, AlgoLimit]) -> dict[str, dict[str, Any]]:
    return {k: asdict(v) for k, v in sorted(limits.items())}
