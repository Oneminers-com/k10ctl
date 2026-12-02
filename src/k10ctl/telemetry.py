"""Defensive telemetry model and parsers for K10 / CRS10 miners.

Because hashboards may not be attached yet (or firmware versions add/change
fields), every parser tolerates missing keys, unknown extra keys, variable
array lengths, and string-vs-number encodings.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any

from k10ctl.protocol import K10Client, ProtocolError


class MinerState(str, Enum):
    MINING = "mining"
    STOPPING = "stopping"
    LOADING = "loading"
    CHECKSUM = "checksum"
    PROGRAMMING = "programming"
    UNKNOWN = "unknown"

    @classmethod
    def from_raw(cls, raw: str | None) -> "MinerState":
        if not raw:
            return cls.UNKNOWN
        norm = raw.strip().lower()
        if norm == "mining":
            return cls.MINING
        if norm in ("stopping", "stopped", "stop", "idle"):
            return cls.STOPPING
        if "load" in norm:
            return cls.LOADING
        if "program" in norm or "burn" in norm or "烧录" in norm:
            return cls.PROGRAMMING
        if "check" in norm or "crc" in norm or "校验" in norm:
            return cls.CHECKSUM
        return cls.UNKNOWN

    @property
    def is_safe_for_writes(self) -> bool:
        return self in (MinerState.MINING, MinerState.STOPPING)


def _to_float(val: Any) -> float | None:
    if val is None or val == "":
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _to_int(val: Any) -> int | None:
    if val is None or val == "":
        return None
    try:
        return int(float(val))
    except (TypeError, ValueError):
        return None


def _to_float_list(val: Any) -> list[float]:
    if val is None:
        return []
    if isinstance(val, list):
        out: list[float] = []
        for item in val:
            f = _to_float(item)
            if f is not None:
                out.append(f)
        return out
    if isinstance(val, str):
        cleaned = val.strip().strip("[]")
        if not cleaned:
            return []
        out = []
        for part in cleaned.split(","):
            f = _to_float(part.strip())
            if f is not None:
                out.append(f)
        return out
    f = _to_float(val)
    return [f] if f is not None else []


def _to_int_list(val: Any) -> list[int]:
    return [int(round(x)) for x in _to_float_list(val)]


def _split_csv_strings(val: Any) -> list[str]:
    if not val:
        return []
    if isinstance(val, list):
        return [str(x).strip() for x in val if str(x).strip()]
    return [p.strip() for p in str(val).split(",") if p.strip()]


KNOWN_MANAGER_KEYS = {
    "version",
    "manager_ver",
    "file_version",
    "s10_type",
    "cr600_ver",
    "fpga_num",
    "fpga_close_num",
    "img_version",
    "golden_version",
    "remark",
    "process",
    "error",
    "miner_exit_reason",
    "golden_error",
    "algo",
    "hashrates_miner",
    "hashrates_miner_native",
    "frequencies",
    "hash_error",
    "hash_error_percent",
    "rejected_pi",
    "fan",
    "boardavgtemper",
    "board0temp1",
    "board0temp2",
    "board1temp1",
    "board1temp2",
    "board2temp1",
    "board2temp2",
    "power_voltage",
    "power_voltage1",
    "power_voltage2",
    "power_current",
    "power_current2",
    "power_current3",
    "power_temp",
    "power_temp1",
    "power_temp2",
    "temper",
    "system_uptime",
    "miner_restart_times",
    "baudrate",
    "current_pool",
    "current_pool_str",
    "disk_info",
    "miner_uart_err",
    "miner_timeout_err",
}


@dataclass
class BoardTelemetry:
    index: int
    temp1: float | None = None
    temp2: float | None = None
    voltages: list[float] = field(default_factory=list)
    currents: list[float] = field(default_factory=list)
    power_temps: list[float] = field(default_factory=list)
    chip_temps: list[float] = field(default_factory=list)
    chip_freqs: list[int] = field(default_factory=list)

    @property
    def max_temp(self) -> float | None:
        vals = [v for v in (self.temp1, self.temp2, *self.chip_temps) if v is not None]
        return max(vals) if vals else None

    @property
    def avg_voltage(self) -> float | None:
        non_zero = [v for v in self.voltages if v > 0]
        if non_zero:
            return round(sum(non_zero) / len(non_zero), 4)
        return round(sum(self.voltages) / len(self.voltages), 4) if self.voltages else None

    @property
    def total_current(self) -> float:
        return round(sum(self.currents), 3)


@dataclass
class ManagerTelemetry:
    version: str = ""
    manager_ver: str = ""
    file_version: int | None = None
    s10_type: int | None = None
    cr600_ver: int | None = None
    fpga_num: int = 0
    fpga_close_num: int = 0
    img_version: str = ""
    golden_version: str = ""
    remark: str = ""
    process: str = ""
    state: MinerState = MinerState.UNKNOWN
    error: str = ""
    errors: list[str] = field(default_factory=list)
    miner_exit_reason: str = ""
    golden_error: str = ""
    algo: str = ""
    hashrate_miner: float | None = None
    hashrate_miner_native: int | None = None
    frequencies: int | None = None
    hash_error: int = 0
    hash_error_percent: str = ""
    rejected_pi: str = ""
    fans: list[int] = field(default_factory=list)
    board_avg_temp: float | None = None
    chip_temps: list[float] = field(default_factory=list)
    boards: list[BoardTelemetry] = field(default_factory=list)
    system_uptime: int = 0
    miner_restart_times: int = 0
    baudrate: int | None = None
    current_pool: int = 0
    current_pool_str: str = ""
    disk_info: str = ""
    miner_uart_err: int = 0
    miner_timeout_err: int = 0
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def max_board_temp(self) -> float | None:
        vals: list[float] = []
        for b in self.boards:
            if b.temp1 is not None:
                vals.append(b.temp1)
            if b.temp2 is not None:
                vals.append(b.temp2)
        if not vals and self.board_avg_temp is not None:
            return self.board_avg_temp
        return max(vals) if vals else None

    @property
    def max_chip_temp(self) -> float | None:
        return max(self.chip_temps) if self.chip_temps else None

    @property
    def max_psu_temp(self) -> float | None:
        vals = [t for b in self.boards for t in b.power_temps]
        return max(vals) if vals else None

    @property
    def avg_voltage(self) -> float | None:
        vals = [v for b in self.boards for v in b.voltages if v > 0]
        if vals:
            return round(sum(vals) / len(vals), 4)
        all_v = [v for b in self.boards for v in b.voltages]
        return round(sum(all_v) / len(all_v), 4) if all_v else None

    @property
    def total_current(self) -> float:
        return round(sum(b.total_current for b in self.boards), 3)

    @property
    def estimated_power_watts(self) -> float:
        total = 0.0
        for b in self.boards:
            for v, c in zip(b.voltages, b.currents):
                total += v * c
        return round(total, 1)


@dataclass
class MinerBoardTelemetry:
    board_index: int
    port: int
    reachable: bool = False
    error: str = ""
    algo: str = ""
    hashrate_avg: float | None = None
    hashrate_cur: float | None = None
    realrate: float | None = None
    solved: int | None = None
    accepted: int | None = None
    rejected: int | None = None
    diff: float | None = None
    uptime: int | None = None
    chip_temps: list[float] = field(default_factory=list)
    hash_error: int | None = None
    hash_error_percent: str = ""
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass
class FullStatus:
    timestamp: str
    ip: str
    reachable: bool
    error: str = ""
    manager: ManagerTelemetry | None = None
    miners: list[MinerBoardTelemetry] = field(default_factory=list)
    freq_auto_mode: int | None = None
    chip_freqs: list[int] = field(default_factory=list)
    prg_progress: int = -1

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        if self.manager is not None:
            d["manager"]["state"] = self.manager.state.value
            d["manager"]["max_board_temp"] = self.manager.max_board_temp
            d["manager"]["max_chip_temp"] = self.manager.max_chip_temp
            d["manager"]["max_psu_temp"] = self.manager.max_psu_temp
            d["manager"]["avg_voltage"] = self.manager.avg_voltage
            d["manager"]["total_current"] = self.manager.total_current
            d["manager"]["estimated_power_watts"] = self.manager.estimated_power_watts
        return d


def parse_manager_telemetry(raw: dict[str, Any], chip_freqs: list[int] | None = None) -> ManagerTelemetry:
    """Defensively parse a `getMngStatus` JSON object into `ManagerTelemetry`."""
    chip_temps = _to_float_list(raw.get("temper"))
    freqs = chip_freqs or []

    v_keys = ("power_voltage", "power_voltage1", "power_voltage2")
    c_keys = ("power_current", "power_current2", "power_current3")
    pt_keys = ("power_temp", "power_temp1", "power_temp2")

    boards: list[BoardTelemetry] = []
    # Distribute chip_temps across 3 boards dynamically (4 per board for 12 chips, tolerant of any N)
    per_board = max(1, len(chip_temps) // 3) if len(chip_temps) >= 3 else len(chip_temps)
    freq_per_board = max(1, len(freqs) // 3) if len(freqs) >= 3 else len(freqs)

    for idx in range(3):
        t_slice = chip_temps[idx * per_board : (idx + 1) * per_board] if chip_temps else []
        if idx == 2 and chip_temps:
            t_slice = chip_temps[idx * per_board :]
        f_slice = freqs[idx * freq_per_board : (idx + 1) * freq_per_board] if freqs else []
        if idx == 2 and freqs:
            f_slice = freqs[idx * freq_per_board :]

        boards.append(
            BoardTelemetry(
                index=idx,
                temp1=_to_float(raw.get(f"board{idx}temp1")),
                temp2=_to_float(raw.get(f"board{idx}temp2")),
                voltages=_to_float_list(raw.get(v_keys[idx])),
                currents=_to_float_list(raw.get(c_keys[idx])),
                power_temps=_to_float_list(raw.get(pt_keys[idx])),
                chip_temps=t_slice,
                chip_freqs=f_slice,
            )
        )

    process_raw = str(raw.get("process", "") or "")
    error_raw = str(raw.get("error", "") or "")
    exit_reason = str(raw.get("miner_exit_reason", "") or "")
    if exit_reason.lower() == "none":
        exit_reason = ""

    extra = {k: v for k, v in raw.items() if k not in KNOWN_MANAGER_KEYS}

    return ManagerTelemetry(
        version=str(raw.get("version", "") or ""),
        manager_ver=str(raw.get("manager_ver", "") or ""),
        file_version=_to_int(raw.get("file_version")),
        s10_type=_to_int(raw.get("s10_type")),
        cr600_ver=_to_int(raw.get("cr600_ver")),
        fpga_num=_to_int(raw.get("fpga_num")) or 0,
        fpga_close_num=_to_int(raw.get("fpga_close_num")) or 0,
        img_version=str(raw.get("img_version", "") or ""),
        golden_version=str(raw.get("golden_version", "") or ""),
        remark=str(raw.get("remark", "") or ""),
        process=process_raw,
        state=MinerState.from_raw(process_raw),
        error=error_raw,
        errors=_split_csv_strings(error_raw),
        miner_exit_reason=exit_reason,
        golden_error=str(raw.get("golden_error", "") or ""),
        algo=str(raw.get("algo", "") or ""),
        hashrate_miner=_to_float(raw.get("hashrates_miner")),
        hashrate_miner_native=_to_int(raw.get("hashrates_miner_native")),
        frequencies=_to_int(raw.get("frequencies")),
        hash_error=_to_int(raw.get("hash_error")) or 0,
        hash_error_percent=str(raw.get("hash_error_percent", "") or ""),
        rejected_pi=str(raw.get("rejected_pi", "") or ""),
        fans=_to_int_list(raw.get("fan")),
        board_avg_temp=_to_float(raw.get("boardavgtemper")),
        chip_temps=chip_temps,
        boards=boards,
        system_uptime=_to_int(raw.get("system_uptime")) or 0,
        miner_restart_times=_to_int(raw.get("miner_restart_times")) or 0,
        baudrate=_to_int(raw.get("baudrate")),
        current_pool=_to_int(raw.get("current_pool")) or 0,
        current_pool_str=str(raw.get("current_pool_str", "") or ""),
        disk_info=str(raw.get("disk_info", "") or ""),
        miner_uart_err=_to_int(raw.get("miner_uart_err")) or 0,
        miner_timeout_err=_to_int(raw.get("miner_timeout_err")) or 0,
        extra=extra,
    )


KNOWN_MINER_KEYS = {
    "algo",
    "hashrate_avg",
    "hashrate_cur",
    "realrate",
    "solved",
    "accepted",
    "rejected",
    "diff",
    "uptime",
    "temper",
    "hash_error",
    "hash_error_percent",
}


def parse_miner_telemetry(board_index: int, port: int, raw: dict[str, Any]) -> MinerBoardTelemetry:
    extra = {k: v for k, v in raw.items() if k not in KNOWN_MINER_KEYS}
    return MinerBoardTelemetry(
        board_index=board_index,
        port=port,
        reachable=True,
        algo=str(raw.get("algo", "") or ""),
        hashrate_avg=_to_float(raw.get("hashrate_avg")),
        hashrate_cur=_to_float(raw.get("hashrate_cur")),
        realrate=_to_float(raw.get("realrate")),
        solved=_to_int(raw.get("solved")),
        accepted=_to_int(raw.get("accepted")),
        rejected=_to_int(raw.get("rejected")),
        diff=_to_float(raw.get("diff")),
        uptime=_to_int(raw.get("uptime")),
        chip_temps=_to_float_list(raw.get("temper")),
        hash_error=_to_int(raw.get("hash_error")),
        hash_error_percent=str(raw.get("hash_error_percent", "") or ""),
        extra=extra,
    )


def collect_full_status(
    client: K10Client,
    *,
    include_miners: bool = True,
    include_freqs: bool = True,
    include_progress: bool = False,
) -> FullStatus:
    """Read-only poll of manager (:5511) and optionally miner ports (:5512-5514)."""
    ts = datetime.now(timezone.utc).isoformat()
    try:
        raw_mng = client.get_mng_status()
    except ProtocolError as exc:
        return FullStatus(timestamp=ts, ip=client.ip, reachable=False, error=str(exc))

    freq_mode: int | None = None
    chip_freqs: list[int] = []
    if include_freqs:
        try:
            freq_mode = client.get_auto_adjust_mode()
            freq_str = (
                client.get_auto_adj_init_freq()
                if freq_mode == 1
                else client.get_init_freq()
            )
            chip_freqs = _to_int_list(freq_str)
        except ProtocolError:
            pass

    mgr = parse_manager_telemetry(raw_mng, chip_freqs=chip_freqs)

    miners: list[MinerBoardTelemetry] = []
    if include_miners:
        for idx, port in enumerate(client.miner_ports):
            try:
                raw_miner = client.get_miner_status(port)
                miners.append(parse_miner_telemetry(idx, port, raw_miner))
            except ProtocolError as exc:
                miners.append(
                    MinerBoardTelemetry(
                        board_index=idx,
                        port=port,
                        reachable=False,
                        error=str(exc),
                    )
                )

    prg_progress = -1
    if include_progress or mgr.state == MinerState.PROGRAMMING:
        try:
            prg_progress = client.get_prg_progress()
        except ProtocolError:
            prg_progress = -1

    return FullStatus(
        timestamp=ts,
        ip=client.ip,
        reachable=True,
        manager=mgr,
        miners=miners,
        freq_auto_mode=freq_mode,
        chip_freqs=chip_freqs,
        prg_progress=prg_progress,
    )
