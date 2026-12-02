"""Configuration loader for k10ctl (~/.k10ctl/config.toml).

FTP credentials are NEVER hardcoded in source code; they must be provided via
~/.k10ctl/config.toml, environment variables (K10CTL_FTP_USER / K10CTL_FTP_PASS),
or explicit CLI flags.
"""

from __future__ import annotations

import os
import stat
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

DEFAULT_HOME = Path.home() / ".k10ctl"
DEFAULT_CONFIG_PATH = DEFAULT_HOME / "config.toml"
DEFAULT_BACKUPS_DIR = DEFAULT_HOME / "backups"
DEFAULT_DB_PATH = DEFAULT_HOME / "history.db"


class ConfigError(RuntimeError):
    """Raised when configuration is missing or invalid."""


@dataclass
class FtpConfig:
    user: str = ""
    password: str = ""
    port: int = 21
    timeout: float = 10.0

    def require_credentials(self) -> tuple[str, str]:
        if not self.user or not self.password:
            raise ConfigError(
                "FTP credentials are not configured. Set [ftp] user/password in "
                f"{DEFAULT_CONFIG_PATH} (run `k10ctl config init`) or export "
                "K10CTL_FTP_USER and K10CTL_FTP_PASS."
            )
        return self.user, self.password


@dataclass
class ApiConfig:
    manager_port: int = 5511
    miner_ports: tuple[int, ...] = (5512, 5513, 5514)
    udp_port: int = 5510
    timeout: float = 2.5
    password: str = ""


@dataclass
class ScanConfig:
    subnets: list[str] = field(default_factory=lambda: ["192.168.1.0/24"])
    broadcast_timeout: float = 1.5
    tcp_timeout: float = 0.35
    workers: int = 64


@dataclass
class AlgoLimit:
    algo: str
    max_freq: int
    default_freq: int
    default_voltage: float | None = None


@dataclass
class AlertConfig:
    board_temp_max: float = 60.0
    psu_temp_max: float = 90.0
    chip_temp_max: float = 85.0
    non_mining_minutes: int = 20
    fan_rpm_min: int = 1000
    fan_rpm_max: int = 9000
    hash_error_burst: int = 100
    macos_notify: bool = True


@dataclass
class DashboardConfig:
    host: str = "127.0.0.1"
    port: int = 8510
    poll_interval_seconds: int = 10
    retention_days: int = 30
    miners: list[str] = field(default_factory=list)


@dataclass
class PathsConfig:
    firmware_dirs: list[str] = field(default_factory=list)
    image_dirs: list[str] = field(default_factory=list)


@dataclass
class AppConfig:
    config_path: Path = DEFAULT_CONFIG_PATH
    backups_dir: Path = DEFAULT_BACKUPS_DIR
    db_path: Path = DEFAULT_DB_PATH
    ftp: FtpConfig = field(default_factory=FtpConfig)
    api: ApiConfig = field(default_factory=ApiConfig)
    scan: ScanConfig = field(default_factory=ScanConfig)
    algos: list[str] = field(default_factory=list)
    algo_limits: dict[str, AlgoLimit] = field(default_factory=dict)
    pool_params: dict[str, str] = field(default_factory=dict)
    alerts: AlertConfig = field(default_factory=AlertConfig)
    dashboard: DashboardConfig = field(default_factory=DashboardConfig)
    paths: PathsConfig = field(default_factory=PathsConfig)


def _as_float(val: Any, default: float) -> float:
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


def _as_int(val: Any, default: int) -> int:
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def load_config(path: Path | str | None = None) -> AppConfig:
    """Load configuration from TOML file + environment overrides."""
    cfg_path = Path(path or os.environ.get("K10CTL_CONFIG", DEFAULT_CONFIG_PATH)).expanduser()
    home_dir = cfg_path.parent
    cfg = AppConfig(
        config_path=cfg_path,
        backups_dir=Path(os.environ.get("K10CTL_BACKUPS_DIR", home_dir / "backups")).expanduser(),
        db_path=Path(os.environ.get("K10CTL_DB_PATH", home_dir / "history.db")).expanduser(),
    )

    raw: dict[str, Any] = {}
    if cfg_path.exists():
        try:
            with cfg_path.open("rb") as fh:
                raw = tomllib.load(fh)
        except Exception as exc:
            raise ConfigError(f"Failed to parse {cfg_path}: {exc}") from exc

    ftp_raw = raw.get("ftp", {})
    cfg.ftp = FtpConfig(
        user=str(ftp_raw.get("user", "")),
        password=str(ftp_raw.get("password", "")),
        port=_as_int(ftp_raw.get("port"), 21),
        timeout=_as_float(ftp_raw.get("timeout"), 10.0),
    )

    api_raw = raw.get("api", {})
    miner_ports_raw = api_raw.get("miner_ports", [5512, 5513, 5514])
    cfg.api = ApiConfig(
        manager_port=_as_int(api_raw.get("manager_port"), 5511),
        miner_ports=tuple(int(p) for p in miner_ports_raw),
        udp_port=_as_int(api_raw.get("udp_port"), 5510),
        timeout=_as_float(api_raw.get("timeout"), 2.5),
        password=str(api_raw.get("password", "")),
    )

    scan_raw = raw.get("scan", {})
    cfg.scan = ScanConfig(
        subnets=[str(s) for s in scan_raw.get("subnets", ["192.168.1.0/24"])],
        broadcast_timeout=_as_float(scan_raw.get("broadcast_timeout"), 1.5),
        tcp_timeout=_as_float(scan_raw.get("tcp_timeout"), 0.35),
        workers=_as_int(scan_raw.get("workers"), 64),
    )

    algos_raw = raw.get("algos", {})
    cfg.algos = [str(a).strip().lower() for a in algos_raw.get("list", []) if str(a).strip()]
    limits_raw = algos_raw.get("limits", {})
    for name, entry in limits_raw.items():
        if isinstance(entry, dict):
            algo_key = str(name).strip().lower()
            cfg.algo_limits[algo_key] = AlgoLimit(
                algo=algo_key,
                max_freq=_as_int(entry.get("max_freq"), 0),
                default_freq=_as_int(entry.get("default_freq"), 0),
                default_voltage=(
                    _as_float(entry["default_voltage"], 0.80)
                    if "default_voltage" in entry and entry["default_voltage"] is not None
                    else None
                ),
            )
            if algo_key not in cfg.algos:
                cfg.algos.append(algo_key)

    pool_params_raw = raw.get("pool_params", {})
    cfg.pool_params = {str(k): str(v) for k, v in pool_params_raw.items()}

    alerts_raw = raw.get("alerts", {})
    cfg.alerts = AlertConfig(
        board_temp_max=_as_float(alerts_raw.get("board_temp_max"), 60.0),
        psu_temp_max=_as_float(alerts_raw.get("psu_temp_max"), 90.0),
        chip_temp_max=_as_float(alerts_raw.get("chip_temp_max"), 85.0),
        non_mining_minutes=_as_int(alerts_raw.get("non_mining_minutes"), 20),
        fan_rpm_min=_as_int(alerts_raw.get("fan_rpm_min"), 1000),
        fan_rpm_max=_as_int(alerts_raw.get("fan_rpm_max"), 9000),
        hash_error_burst=_as_int(alerts_raw.get("hash_error_burst"), 100),
        macos_notify=bool(alerts_raw.get("macos_notify", True)),
    )

    dash_raw = raw.get("dashboard", {})
    cfg.dashboard = DashboardConfig(
        host=str(dash_raw.get("host", "127.0.0.1")),
        port=_as_int(dash_raw.get("port"), 8510),
        poll_interval_seconds=_as_int(dash_raw.get("poll_interval_seconds"), 10),
        retention_days=_as_int(dash_raw.get("retention_days"), 30),
        miners=[str(m) for m in dash_raw.get("miners", [])],
    )

    paths_raw = raw.get("paths", {})
    cfg.paths = PathsConfig(
        firmware_dirs=[str(p) for p in paths_raw.get("firmware_dirs", [])],
        image_dirs=[str(p) for p in paths_raw.get("image_dirs", [])],
    )

    # Environment variable overrides
    if env_user := os.environ.get("K10CTL_FTP_USER"):
        cfg.ftp.user = env_user
    if env_pass := os.environ.get("K10CTL_FTP_PASS"):
        cfg.ftp.password = env_pass
    if env_api_pw := os.environ.get("K10CTL_API_PASSWORD"):
        cfg.api.password = env_api_pw

    return cfg


def write_config_file(
    path: Path | str,
    *,
    ftp_user: str,
    ftp_password: str,
    api_password: str = "",
    subnets: list[str] | None = None,
    miners: list[str] | None = None,
    overwrite: bool = False,
) -> Path:
    """Write a complete ~/.k10ctl/config.toml with restrictive 0600 permissions."""
    target = Path(path).expanduser()
    if target.exists() and not overwrite:
        raise ConfigError(f"{target} already exists (pass --force to overwrite).")
    target.parent.mkdir(parents=True, exist_ok=True)

    subnet_list = subnets or ["192.168.1.0/24"]
    miner_list = miners or []

    def _toml_str(s: str) -> str:
        escaped = s.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"'

    def _toml_list(items: list[str]) -> str:
        return "[" + ", ".join(_toml_str(i) for i in items) + "]"

    content = f"""# k10ctl configuration (permissions 0600)

[ftp]
user = {_toml_str(ftp_user)}
password = {_toml_str(ftp_password)}
port = 21
timeout = 10.0

[api]
manager_port = 5511
miner_ports = [5512, 5513, 5514]
udp_port = 5510
timeout = 2.5
password = {_toml_str(api_password)}

[scan]
subnets = {_toml_list(subnet_list)}
broadcast_timeout = 1.5
tcp_timeout = 0.35
workers = 64

[algos]
list = ["alep", "karlsen", "rxd", "blake3", "kaspa", "ton", "odocrypt", "wala"]

[algos.limits]
alep = {{ max_freq = 360, default_freq = 350, default_voltage = 0.80 }}
karlsen = {{ max_freq = 340, default_freq = 320, default_voltage = 0.80 }}
rxd = {{ max_freq = 320, default_freq = 300, default_voltage = 0.80 }}
blake3 = {{ max_freq = 420, default_freq = 400, default_voltage = 0.80 }}
kaspa = {{ max_freq = 380, default_freq = 370, default_voltage = 0.80 }}
ton = {{ max_freq = 360, default_freq = 340, default_voltage = 0.80 }}
odocrypt = {{ max_freq = 280, default_freq = 260, default_voltage = 0.80 }}
wala = {{ max_freq = 260, default_freq = 240, default_voltage = 0.80 }}

[pool_params]
default = "-p x --dev-debug --hash-error-period 600 --hash-error-max 30"
fish = "--easy-target 0x7fffffff --f2pool-kaspa"
"666pool" = "--666pool-kaspa"
icemining = "-J 1000 --pool_type icemining"
humpool = "-J 1000 --pool_type humpool"

[alerts]
board_temp_max = 60.0
psu_temp_max = 90.0
chip_temp_max = 85.0
non_mining_minutes = 20
fan_rpm_min = 1000
fan_rpm_max = 9000
hash_error_burst = 100
macos_notify = true

[dashboard]
host = "127.0.0.1"
port = 8510
poll_interval_seconds = 10
retention_days = 30
miners = {_toml_list(miner_list)}
"""
    target.write_text(content, encoding="utf-8")
    os.chmod(target, stat.S_IRUSR | stat.S_IWUSR)
    return target
