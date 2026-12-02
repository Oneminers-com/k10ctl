"""Command-line interface for k10ctl (macOS replacement for SuperScalar K10Tool).

Every command supports `--json` for machine-readable scripting output.
Read-only by default; every write requires an explicit subcommand and enforces:
  - state guard (never writes during loading/checksum/programming)
  - pre-write backup to ~/.k10ctl/backups/<ip>/<timestamp>/
  - frequency cap against freq_uplimit.csv (unless --i-know-what-im-doing)
"""

from __future__ import annotations

import argparse
import getpass
import json
import posixpath
import sys
import time
from pathlib import Path
from typing import Any

from k10ctl import __version__
from k10ctl.aes import AesError
from k10ctl.backup import create_backup, list_backups, restore_backup
from k10ctl.burn import (
    BURN_EXPECTATION_NOTE,
    BurnError,
    burn_algorithm_image,
    burn_remote_image,
    get_burn_progress,
    list_remote_images,
    poll_burn_progress,
)
from k10ctl.config import AppConfig, ConfigError, DEFAULT_CONFIG_PATH, load_config, write_config_file
from k10ctl.configs import (
    GlobalCsv,
    PoolEntry,
    SetConfigCsv,
    ValidationError,
    limits_to_dict,
    merge_algo_limits,
    parse_freq_uplimit_csv,
    validate_pool_entry,
)
from k10ctl.discovery import scan_miners
from k10ctl.firmware import (
    FirmwareError,
    list_remote_firmwares,
    rollback_firmware,
    upload_firmware,
)
from k10ctl.ftp_client import FtpError, K10FtpClient
from k10ctl.protocol import K10Client, ProtocolError
from k10ctl.safety import (
    check_write_state,
    validate_board_temp_limit,
    validate_current_limit,
    validate_fan_rpm,
    validate_frequency,
    validate_psu_temp_limit,
    validate_target_temp,
    validate_voltage,
)
from k10ctl.server import run_dashboard_server
from k10ctl.telemetry import FullStatus, _to_int_list, collect_full_status


def _emit_json(data: Any) -> None:
    print(json.dumps(data, indent=2, ensure_ascii=False))


def _make_client(ip: str, cfg: AppConfig) -> K10Client:
    return K10Client(
        ip,
        manager_port=cfg.api.manager_port,
        miner_ports=cfg.api.miner_ports,
        timeout=cfg.api.timeout,
        api_password=cfg.api.password,
    )


def _fmt_uptime(sec: int) -> str:
    days, rem = divmod(max(0, sec), 86400)
    hours, rem = divmod(rem, 3600)
    mins, secs = divmod(rem, 60)
    if days:
        return f"{days}d {hours:02d}:{mins:02d}:{secs:02d}"
    return f"{hours:02d}:{mins:02d}:{secs:02d}"


def _render_status_text(st: FullStatus) -> str:
    if not st.reachable or st.manager is None:
        return f"[{st.timestamp}] {st.ip}  OFFLINE  ({st.error})"
    m = st.manager
    fans = ", ".join(str(f) for f in m.fans) if m.fans else "—"
    lines = [
        f"Miner:    {st.ip}  [{m.state.value.upper()}] (raw process={m.process!r})",
        f"Firmware: {m.version}  (manager_ver={m.manager_ver or '?'}, s10_type={m.s10_type}, cr600_ver={m.cr600_ver})",
        f"Algo:     {m.algo or '—'}  |  Hashrate: {m.hashrate_miner or 0:.3f} (native {m.hashrate_miner_native or 0})  |  Freq: {m.frequencies or 0} MHz",
        f"Fans:     {fans} RPM  |  Board Avg Temp: {m.board_avg_temp if m.board_avg_temp is not None else '—'} C",
        f"Power:    Avg {m.avg_voltage or 0:.3f} V  |  Total {m.total_current:.2f} A  |  Est {m.estimated_power_watts:.1f} W",
        f"FPGAs:    {m.fpga_num} active / {m.fpga_close_num} closed  |  Hash Errors: {m.hash_error} ({m.hash_error_percent or '0%'})",
        f"Uptime:   {_fmt_uptime(m.system_uptime)}  |  Restarts: {m.miner_restart_times}  |  Pool: {m.current_pool_str or '(none)'}",
        f"Remark:   {m.remark or '—'}",
    ]
    if st.chip_freqs:
        mode = "auto-adj" if st.freq_auto_mode == 1 else "fixed"
        lines.append(f"Freqs:    mode={mode} chips={st.chip_freqs}")
    lines.append("Boards:")
    for idx, b in enumerate(m.boards):
        mp = st.miners[idx] if idx < len(st.miners) else None
        mp_txt = (
            f"port {mp.port} avg={mp.hashrate_avg} acc={mp.accepted} rej={mp.rejected}"
            if (mp and mp.reachable)
            else f"port {mp.port if mp else 5512 + idx} unreachable"
        )
        lines.append(
            f"  S{idx + 1}: temp={b.temp1}/{b.temp2}C  chips={b.chip_temps}  "
            f"V={b.voltages}  I={b.currents}  PSU_T={b.power_temps}  [{mp_txt}]"
        )
    if m.error:
        lines.append(f"Errors:   {m.error}")
    return "\n".join(lines)


# ---- Subcommand handlers ----

def cmd_scan(args: argparse.Namespace, cfg: AppConfig) -> int:
    subnets = args.subnet if args.subnet else cfg.scan.subnets
    if args.timeout is not None:
        cfg.scan.broadcast_timeout = args.timeout
    miners = scan_miners(
        api_cfg=cfg.api,
        scan_cfg=cfg.scan,
        subnets=subnets,
        use_broadcast=not args.no_broadcast,
        use_sweep=not args.no_sweep,
        sweep_only_if_empty=args.sweep_fallback_only,
    )
    if args.json:
        _emit_json({"subnets": subnets, "count": len(miners), "miners": [m.to_dict() for m in miners]})
        return 0
    if not miners:
        print(f"No K10/CRS10 miners found (subnets={subnets}).")
        return 0
    print(f"{'IP':<16} {'METHOD':<10} {'STATE':<11} {'FIRMWARE':<12} {'ALGO':<9} {'UPTIME':<10} {'REMARK'}")
    print("-" * 82)
    for m in miners:
        print(
            f"{m.ip:<16} {m.method:<10} {m.process or '?':<11} {m.version or '?':<12} "
            f"{m.algo or '?':<9} {_fmt_uptime(m.system_uptime):<10} {m.remark}"
        )
    return 0


def cmd_status(args: argparse.Namespace, cfg: AppConfig) -> int:
    client = _make_client(args.ip, cfg)
    try:
        while True:
            st = collect_full_status(
                client,
                include_miners=not args.no_miners,
                include_freqs=not args.no_freqs,
                include_progress=True,
            )
            if args.json:
                if args.watch:
                    print(json.dumps(st.to_dict(), ensure_ascii=False), flush=True)
                else:
                    _emit_json(st.to_dict())
            else:
                if args.watch:
                    print("\x1b[2J\x1b[H", end="")
                    print(f"[{st.timestamp}] (interval {args.interval}s — Ctrl-C to stop)\n")
                print(_render_status_text(st), flush=True)

            if not args.watch:
                return 0 if st.reachable else 2
            time.sleep(args.interval)
    except KeyboardInterrupt:
        return 0


def cmd_pool_get(args: argparse.Namespace, cfg: AppConfig) -> int:
    with K10FtpClient(args.ip, cfg.ftp) as ftp:
        cur_fw = ftp.read_current_firmware_dir()
        raw_csv = ftp.read_text(posixpath.join(cur_fw, "global.csv"))
    gcsv = GlobalCsv.parse(raw_csv)
    payload = {"ip": args.ip, "firmware_dir": cur_fw, **gcsv.to_dict()}
    if args.json:
        _emit_json(payload)
        return 0
    print(f"IP: {args.ip}  Firmware: {cur_fw}")
    print(f"Algo: {payload['algo']}  Active pool index: {payload['pool_idx']}  Load image: {payload['load_image']}")
    for idx, p in enumerate(payload["pools"], start=1):
        print(f"  Pool {idx}: {p['url']}  user={p['user']}  extra={p['extra_args']}")
    return 0


def cmd_pool_set(args: argparse.Namespace, cfg: AppConfig) -> int:
    algo = args.algo.strip().lower()
    if cfg.algos and algo not in cfg.algos and not args.allow_unknown_algo:
        raise ValidationError(
            f"Algorithm {algo!r} is not in configured algos {cfg.algos}. "
            f"Add it to ~/.k10ctl/config.toml [algos].list or pass --allow-unknown-algo."
        )

    param_profile = args.param or "default"
    extra_params = args.extra_args
    if extra_params is None:
        base = cfg.pool_params.get("default", "-p x --dev-debug --hash-error-period 600 --hash-error-max 30")
        if param_profile != "default":
            profile_str = cfg.pool_params.get(param_profile)
            if not profile_str:
                raise ValidationError(
                    f"Unknown pool param profile {param_profile!r} (known: {sorted(cfg.pool_params)})"
                )
            extra_params = f"{profile_str} {base}".strip()
        else:
            extra_params = base

    pool_specs: list[tuple[str, str]] = [(args.pool1, args.user1)]
    if args.pool2 or args.user2:
        if not (args.pool2 and args.user2):
            raise ValidationError("Both --pool2 and --user2 must be provided together.")
        pool_specs.append((args.pool2, args.user2))
    if args.pool3 or args.user3:
        if not (args.pool3 and args.user3):
            raise ValidationError("Both --pool3 and --user3 must be provided together.")
        pool_specs.append((args.pool3, args.user3))

    warnings: list[str] = []
    entries: list[PoolEntry] = []
    for url, usr in pool_specs:
        warnings.extend(validate_pool_entry(url, usr))
        entries.append(PoolEntry(url=url.strip(), user=usr.strip(), extra_args=extra_params))

    # Pad to 3 slots (mirroring K10Tool / global.csv convention)
    while len(entries) < 3:
        entries.append(entries[-1])

    client = _make_client(args.ip, cfg)
    state_info = check_write_state(client, wait=args.wait)

    result: dict[str, Any] = {
        "ip": args.ip,
        "dry_run": args.dry_run,
        "method": "ftp" if args.via_ftp else "api",
        "device_state": state_info.state.value,
        "algo": algo,
        "pools": [e.to_dict() for e in entries],
        "warnings": warnings,
    }

    if args.dry_run:
        if args.json:
            _emit_json(result)
        else:
            print(f"[DRY-RUN] Would update pools on {args.ip} (state={state_info.state.value}, method={result['method']}):")
            print(f"  algo={algo}")
            for i, e in enumerate(entries, start=1):
                print(f"  pool{i}: {e.to_cli_args()}")
            for w in warnings:
                print(f"  WARNING: {w}")
        return 0

    backup = create_backup(args.ip, cfg, note=f"pre-pool-set algo={algo}", client=client)
    result["backup_dir"] = backup.backup_dir

    if args.via_ftp:
        with K10FtpClient(args.ip, cfg.ftp) as ftp:
            cur_fw = ftp.read_current_firmware_dir()
            gcsv_path = posixpath.join(cur_fw, "global.csv")
            gcsv = GlobalCsv.parse(ftp.read_text(gcsv_path))
            gcsv.set_pools(entries)
            gcsv.set_scalar("algo", algo, "string")
            gcsv.set_scalar("pool_idx", str(args.pool_idx), "int")
            ftp.write_text(gcsv_path, gcsv.serialize())
        result["applied"] = True
    else:
        echoes: list[str] = []
        echoes.append(client.set_pool_algo(algo))
        for idx, entry in enumerate(entries, start=1):
            echoes.append(client.set_pool_slot(idx, entry.url, entry.user, entry.extra_args))
        result["applied"] = True
        result["echoes"] = echoes

    if args.json:
        _emit_json(result)
    else:
        print(f"Pools updated on {args.ip} (backup: {backup.backup_dir}).")
        for w in warnings:
            print(f"  WARNING: {w}")
    return 0


def cmd_config_init(args: argparse.Namespace, _cfg: AppConfig) -> int:
    target = Path(args.config or DEFAULT_CONFIG_PATH).expanduser()
    ftp_user = args.ftp_user
    ftp_pass = args.ftp_pass
    if not ftp_user:
        ftp_user = input("FTP username: ").strip()
    if not ftp_pass:
        ftp_pass = getpass.getpass("FTP password: ").strip()
    if not ftp_user or not ftp_pass:
        raise ConfigError("FTP username and password must not be empty.")
    written = write_config_file(
        target,
        ftp_user=ftp_user,
        ftp_password=ftp_pass,
        api_password=args.api_password or "",
        subnets=args.subnet or ["192.168.1.0/24"],
        miners=args.miner or [],
        overwrite=args.force,
    )
    if args.json:
        _emit_json({"config_path": str(written), "permissions": "0600"})
    else:
        print(f"Wrote {written} (chmod 0600).")
    return 0


def cmd_config_get(args: argparse.Namespace, cfg: AppConfig) -> int:
    client = _make_client(args.ip, cfg)
    with K10FtpClient(args.ip, cfg.ftp) as ftp:
        cur_fw = ftp.read_current_firmware_dir()
        setcfg = SetConfigCsv.parse(ftp.read_text(posixpath.join(cur_fw, "setconfig.csv")))
        dev_limits = {}
        try:
            dev_limits = parse_freq_uplimit_csv(ftp.read_text(posixpath.join(cur_fw, "freq_uplimit.csv")))
        except FtpError:
            pass

    auto_mode = client.get_auto_adjust_mode()
    init_freq = client.get_init_freq()
    auto_adj_freq = client.get_auto_adj_init_freq()
    merged_limits = merge_algo_limits(cfg.algo_limits, dev_limits)

    payload = {
        "ip": args.ip,
        "firmware_dir": cur_fw,
        "setconfig": setcfg.to_dict(),
        "freq_auto_mode": auto_mode,
        "init_freq": _to_int_list(init_freq),
        "auto_adj_init_freq": _to_int_list(auto_adj_freq),
        "freq_uplimit": limits_to_dict(merged_limits),
    }
    if args.json:
        _emit_json(payload)
        return 0
    print(f"IP: {args.ip}  Firmware: {cur_fw}")
    print("setconfig.csv:")
    for k, v in payload["setconfig"].items():
        print(f"  {k}: {v}")
    print(f"Frequency mode: {'auto-adjust (1)' if auto_mode == 1 else f'fixed ({auto_mode})'}")
    print(f"  init_freq:          {payload['init_freq']}")
    print(f"  auto_adj_init_freq: {payload['auto_adj_init_freq']}")
    print("freq_uplimit (device + config):")
    for algo, lim in payload["freq_uplimit"].items():
        v_str = f"  volt={lim['default_voltage']}V" if lim["default_voltage"] is not None else ""
        print(f"  {algo:<10} max={lim['max_freq']} MHz  default={lim['default_freq']} MHz{v_str}")
    return 0


def cmd_config_set(args: argparse.Namespace, cfg: AppConfig) -> int:
    # Validate requested mutations upfront before touching device
    ops: list[tuple[str, Any]] = []
    if args.fan is not None and args.fan_auto:
        raise ValidationError("Specify either --fan <rpm> or --fan-auto, not both.")
    if args.freq is not None and args.freq_auto is not None:
        raise ValidationError("Specify either --freq <MHz> or --freq-auto <MHz>, not both.")

    if args.fan is not None:
        ops.append(("setFanSpeed", validate_fan_rpm(args.fan)))
    if args.fan_auto:
        ops.append(("setAutoFanSpeed", "true"))
    if args.voltage is not None:
        ops.append(("setVoltage", validate_voltage(args.voltage)))
    if args.board_temp is not None:
        ops.append(("setBoardTmpThreshold", validate_board_temp_limit(args.board_temp)))
    if args.psu_temp is not None:
        ops.append(("setPwrTmpThreshold", validate_psu_temp_limit(args.psu_temp)))
    if args.current_limit is not None:
        ops.append(("setCurThreshold", validate_current_limit(args.current_limit)))
    if args.target_temp is not None:
        ops.append(("setAdjTemper", validate_target_temp(args.target_temp)))
    if args.freq is not None:
        ops.append(("set190InitFreq", args.freq))
    if args.freq_auto is not None:
        ops.append(("set190AutoAdjAllInitFreq", args.freq_auto))
    if args.save_mids:
        ops.append(("saveMidsFreq", None))

    if not ops:
        raise ValidationError("No config parameters specified to set.")

    client = _make_client(args.ip, cfg)
    state_info = check_write_state(client, wait=args.wait)

    # Load live freq_uplimit.csv to enforce frequency cap
    dev_limits = {}
    if args.freq is not None or args.freq_auto is not None:
        try:
            with K10FtpClient(args.ip, cfg.ftp) as ftp:
                cur_fw = ftp.read_current_firmware_dir()
                dev_limits = parse_freq_uplimit_csv(ftp.read_text(posixpath.join(cur_fw, "freq_uplimit.csv")))
        except (FtpError, ConfigError):
            pass
        merged = merge_algo_limits(cfg.algo_limits, dev_limits)
        active_algo = (args.algo or state_info.algo or "").strip().lower()
        req_freq = args.freq if args.freq is not None else args.freq_auto
        validate_frequency(
            req_freq,
            active_algo,
            merged,
            force_override=args.i_know_what_im_doing,
        )

    result: dict[str, Any] = {
        "ip": args.ip,
        "dry_run": args.dry_run,
        "device_state": state_info.state.value,
        "algo": state_info.algo,
        "operations": [{"command": k, "value": v} for k, v in ops],
    }

    if args.dry_run:
        if args.json:
            _emit_json(result)
        else:
            print(f"[DRY-RUN] Would apply {len(ops)} config change(s) to {args.ip} (state={state_info.state.value}):")
            for k, v in ops:
                print(f"  {k}" + (f"|{v}" if v is not None else ""))
        return 0

    backup = create_backup(args.ip, cfg, note="pre-config-set", client=client)
    result["backup_dir"] = backup.backup_dir

    applied: list[dict[str, Any]] = []
    for cmd_name, val in ops:
        if cmd_name == "setFanSpeed":
            echo = client.set_fan_speed(val)
        elif cmd_name == "setAutoFanSpeed":
            echo = client.set_auto_fan_speed()
        elif cmd_name == "setVoltage":
            echo = client.set_voltage(val)
        elif cmd_name == "setBoardTmpThreshold":
            echo = client.set_board_temp_threshold(val)
        elif cmd_name == "setPwrTmpThreshold":
            echo = client.set_psu_temp_threshold(val)
        elif cmd_name == "setCurThreshold":
            echo = client.set_current_threshold(val)
        elif cmd_name == "setAdjTemper":
            echo = client.set_adj_temp(val)
        elif cmd_name == "set190InitFreq":
            echo = client.set_init_freq(val)
        elif cmd_name == "set190AutoAdjAllInitFreq":
            echo = client.set_auto_adj_freq(val)
        elif cmd_name == "saveMidsFreq":
            echo = client.save_mids_freq()
        else:
            raise ValidationError(f"Unknown op {cmd_name}")
        applied.append({"command": cmd_name, "value": val, "echo": echo})

    result["applied"] = applied
    if args.json:
        _emit_json(result)
    else:
        print(f"Applied {len(applied)} change(s) to {args.ip} (backup: {backup.backup_dir}):")
        for item in applied:
            print(f"  {item['command']} = {item['value']}  (echo: {item['echo']})")
    return 0


def cmd_firmware_list(args: argparse.Namespace, cfg: AppConfig) -> int:
    data = list_remote_firmwares(args.ip, cfg)
    if args.json:
        _emit_json(data)
        return 0
    print(f"Active firmware on {args.ip}: {data['current']}")
    for entry in data["installed"]:
        mark = "*" if entry["active"] else " "
        print(f"  {mark} {entry['name']:<20} {entry['mtime']}")
    return 0


def cmd_firmware_upload(args: argparse.Namespace, cfg: AppConfig) -> int:
    dry_run = not args.apply or args.dry_run

    def _prog(fname: str, idx: int, total: int) -> None:
        if not args.json:
            print(f"  Uploading [{idx}/{total}] {fname}...", flush=True)

    res = upload_firmware(
        args.ip,
        cfg,
        args.dir,
        version_override=args.version,
        overwrite_global=args.overwrite_global,
        reboot=not args.no_reboot,
        dry_run=dry_run,
        wait_safe_state=args.wait,
        on_progress=_prog,
    )
    if args.json:
        _emit_json(res)
        return 0
    tag = "[DRY-RUN]" if dry_run else "[APPLIED]"
    print(f"{tag} Firmware upload {res['package']['version']} -> {args.ip}")
    print(f"  Previous: {res['previous_firmware']}  ->  Target: {res['target_firmware']}")
    for step in res["steps"]:
        print(f"  - {step}")
    if dry_run:
        print("\nPass --apply to execute this firmware upload on the live board.")
    else:
        print(f"\nBackup saved to: {res.get('backup_dir')}")
        print(f"Rollback command: {res['rollback_command']}")
    return 0


def cmd_firmware_rollback(args: argparse.Namespace, cfg: AppConfig) -> int:
    dry_run = not args.apply or args.dry_run
    res = rollback_firmware(
        args.ip,
        cfg,
        target_version=args.to,
        reboot=not args.no_reboot,
        dry_run=dry_run,
        wait_safe_state=args.wait,
    )
    if args.json:
        _emit_json(res)
        return 0
    tag = "[DRY-RUN]" if dry_run else "[APPLIED]"
    print(f"{tag} Firmware rollback on {args.ip}: {res['from_firmware']} -> {res['to_firmware']}")
    if dry_run:
        for s in res.get("steps", []):
            print(f"  - {s}")
        print("\nPass --apply to execute rollback.")
    return 0


def cmd_algo_list(args: argparse.Namespace, cfg: AppConfig) -> int:
    dev_limits = {}
    if args.ip:
        with K10FtpClient(args.ip, cfg.ftp) as ftp:
            cur_fw = ftp.read_current_firmware_dir()
            try:
                dev_limits = parse_freq_uplimit_csv(ftp.read_text(posixpath.join(cur_fw, "freq_uplimit.csv")))
            except FtpError:
                pass
    merged = merge_algo_limits(cfg.algo_limits, dev_limits)
    payload = {"algos": cfg.algos, "limits": limits_to_dict(merged)}
    if args.json:
        _emit_json(payload)
        return 0
    print(f"{'ALGO':<12} {'MAX_FREQ':<10} {'DEFAULT':<10} {'VOLTAGE'}")
    print("-" * 44)
    for name in sorted(set(cfg.algos) | set(merged.keys())):
        lim = merged.get(name)
        if lim:
            v = f"{lim.default_voltage:.2f}V" if lim.default_voltage is not None else "—"
            print(f"{name:<12} {lim.max_freq:<10} {lim.default_freq:<10} {v}")
        else:
            print(f"{name:<12} {'—':<10} {'—':<10} —")
    return 0


def cmd_algo_images(args: argparse.Namespace, cfg: AppConfig) -> int:
    data = list_remote_images(args.ip, cfg)
    if args.json:
        _emit_json(data)
        return 0
    print(f"Hashboard images on {args.ip} ({data['remote_dir']}):")
    for im in data["images"]:
        print(f"  {im['name']:<24} {im['size_mb']:>7.2f} MiB  {im['mtime']}")
    return 0


def cmd_algo_burn(args: argparse.Namespace, cfg: AppConfig) -> int:
    dry_run = not args.apply or args.dry_run

    if not args.img and not args.remote:
        raise ValidationError("Specify either --img <local.img> or --remote <name.img>.")
    if args.img and args.remote:
        raise ValidationError("Specify either --img or --remote, not both.")

    def _upload_prog(sent: int, total: int) -> None:
        if not args.json and total > 0:
            pct = sent * 100.0 / total
            print(f"\r  Uploading image: {pct:5.1f}% ({sent // (1024*1024)}/{total // (1024*1024)} MiB)", end="", flush=True)

    def _burn_tick(snap: dict[str, Any], elapsed: float) -> None:
        if not args.json:
            print(
                f"  [{int(elapsed)}s] state={snap.get('state')} progress={snap.get('progress')}%",
                flush=True,
            )

    if not args.json:
        print(f"NOTE: {BURN_EXPECTATION_NOTE}")

    if args.remote:
        res = burn_remote_image(
            args.ip,
            cfg,
            args.remote,
            dry_run=dry_run,
            wait_safe_state=args.wait,
            wait_completion=not args.no_wait,
            poll_interval=args.interval,
            on_burn_tick=_burn_tick,
        )
    else:
        res = burn_algorithm_image(
            args.ip,
            cfg,
            args.img,
            dry_run=dry_run,
            wait_safe_state=args.wait,
            wait_completion=not args.no_wait,
            poll_interval=args.interval,
            on_upload_progress=_upload_prog,
            on_burn_tick=_burn_tick,
        )
    if args.json:
        _emit_json(res)
        return 0
    if dry_run:
        print(f"\n[DRY-RUN] Algorithm burn plan for {args.ip}:")
        for s in res["steps"]:
            print(f"  - {s}")
        print("\nPass --apply to upload and start burning.")
    elif res.get("detached"):
        print(f"\nDetached from polling. Resume anytime with: {res['resume_command']}")
    else:
        print(f"\nBurn polling finished: {res.get('final_progress')}")
    return 0


def cmd_algo_progress(args: argparse.Namespace, cfg: AppConfig) -> int:
    client = _make_client(args.ip, cfg)
    if args.watch:
        def _tick(snap: dict[str, Any], elapsed: float) -> None:
            if args.json:
                print(json.dumps(snap, ensure_ascii=False), flush=True)
            else:
                print(f"[{int(elapsed)}s] {args.ip} state={snap['state']} progress={snap['progress']}%", flush=True)

        try:
            poll_burn_progress(client, poll_interval=args.interval, on_tick=_tick)
        except KeyboardInterrupt:
            return 0
        return 0

    snap = get_burn_progress(client)
    if args.json:
        _emit_json(snap)
    else:
        print(f"{args.ip}: state={snap['state']} (process={snap['process']!r}) progress={snap['progress']}%")
    return 0


def cmd_control(args: argparse.Namespace, cfg: AppConfig) -> int:
    client = _make_client(args.ip, cfg)
    action = args.action
    dry_run = args.dry_run

    # State guard for intrusive control actions
    state_guarded = action in (
        "start",
        "stop",
        "reboot",
        "allow-load",
        "forbid-load",
        "set-network",
    )
    if state_guarded and not dry_run:
        check_write_state(client, wait=args.wait)

    if dry_run:
        payload = {"ip": args.ip, "action": action, "dry_run": True}
        if args.json:
            _emit_json(payload)
        else:
            print(f"[DRY-RUN] Would send `{action}` to {args.ip}")
        return 0

    ok: Any = True
    if action == "start":
        ok = client.start()
    elif action == "stop":
        ok = client.stop()
    elif action == "reboot":
        ok = client.reboot()
    elif action == "flash-led":
        ok = client.led_on()
    elif action == "led-off":
        ok = client.led_off()
    elif action == "allow-load":
        ok = client.allow_load_image()
    elif action == "forbid-load":
        ok = client.forbid_load_image()
    elif action == "check-algo-crc":
        ok = client.check_algo_crc()
    elif action == "check-golden-crc":
        ok = client.check_golden_crc()
    elif action == "update-chip-num":
        ok = client.update_chip_num()
    elif action == "set-network":
        if not (args.new_ip and args.gateway and args.netmask):
            raise ValidationError("set-network requires --new-ip, --gateway, and --netmask.")
        create_backup(args.ip, cfg, note=f"pre-set-network {args.new_ip}", client=client)
        ok = client.set_network(args.new_ip, args.gateway, args.netmask, args.dns)
    elif action == "set-remark":
        if args.remark is None:
            raise ValidationError("set-remark requires --remark <text>.")
        ok = client.modify_remark(args.remark)
    else:
        raise ValidationError(f"Unknown control action: {action}")

    payload = {"ip": args.ip, "action": action, "ok": ok}
    if args.json:
        _emit_json(payload)
    else:
        print(f"{args.ip}: `{action}` -> ok={ok}")
    return 0


def cmd_backup(args: argparse.Namespace, cfg: AppConfig) -> int:
    res = create_backup(args.ip, cfg, note=args.note or "")
    if args.json:
        _emit_json(res.to_dict())
    else:
        print(f"Backup created: {res.backup_dir}")
        print(f"  Current firmware: {res.current_firmware}")
        print(f"  Files ({len(res.files)}): {', '.join(res.files)}")
    return 0


def cmd_backups_list(args: argparse.Namespace, cfg: AppConfig) -> int:
    items = list_backups(cfg, ip=args.ip)
    if args.json:
        _emit_json({"backups": items})
        return 0
    if not items:
        print("No backups found.")
        return 0
    for b in items:
        print(
            f"{b.get('ip','?'):<16} {b.get('timestamp','?'):<28} "
            f"{b.get('current_firmware','?'):<26} {b.get('note','')}"
        )
        print(f"  path: {b.get('backup_dir')}")
    return 0


def cmd_restore(args: argparse.Namespace, cfg: AppConfig) -> int:
    dry_run = not args.apply or args.dry_run
    res = restore_backup(
        args.ip,
        cfg,
        args.backup,
        restore_pointer=args.restore_pointer,
        dry_run=dry_run,
        wait_safe_state=args.wait,
    )
    if args.json:
        _emit_json(res)
        return 0
    tag = "[DRY-RUN]" if dry_run else "[APPLIED]"
    print(f"{tag} Restore backup {res['backup_dir']} -> {args.ip}")
    for act in res["actions"]:
        print(f"  - {act}")
    if dry_run:
        print("\nPass --apply to restore files to the miner.")
    return 0


def cmd_serve(args: argparse.Namespace, cfg: AppConfig) -> int:
    miners: list[str] | None = None
    if args.miners:
        miners = [m.strip() for m in args.miners.split(",") if m.strip()]
    run_dashboard_server(
        cfg,
        host=args.host,
        port=args.port,
        miners=miners,
        poll_interval=args.interval,
        db_path=args.db,
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Output JSON")
    common.add_argument("--config", default=argparse.SUPPRESS, help="Path to config.toml")

    parser = argparse.ArgumentParser(
        prog="k10ctl",
        description="macOS-native control and telemetry CLI for SuperScalar K10 (CRS10) miners",
        parents=[common],
    )
    parser.add_argument("--version", action="version", version=f"k10ctl {__version__}")

    sub = parser.add_subparsers(dest="command", required=True)

    # scan
    p_scan = sub.add_parser("scan", parents=[common], help="Discover miners via UDP 5510 and TCP 5511 sweep")
    p_scan.add_argument("--subnet", action="append", help="CIDR subnet(s) to sweep/broadcast (repeatable)")
    p_scan.add_argument("--timeout", type=float, help="UDP broadcast wait timeout in seconds")
    p_scan.add_argument("--no-broadcast", action="store_true", help="Skip UDP 5510 broadcast")
    p_scan.add_argument("--no-sweep", action="store_true", help="Skip TCP 5511 subnet sweep")
    p_scan.add_argument("--sweep-fallback-only", action="store_true", help="Only TCP sweep if UDP finds nothing")
    p_scan.set_defaults(func=cmd_scan)

    # status
    p_status = sub.add_parser("status", parents=[common], help="Show live miner telemetry")
    p_status.add_argument("ip", help="Miner IP address")
    p_status.add_argument("--watch", action="store_true", help="Continuously poll and refresh")
    p_status.add_argument("--interval", type=float, default=5.0, help="Watch poll interval seconds (default 5)")
    p_status.add_argument("--no-miners", action="store_true", help="Skip per-board ports 5512-5514")
    p_status.add_argument("--no-freqs", action="store_true", help="Skip per-chip frequency queries")
    p_status.set_defaults(func=cmd_status)

    # pool
    p_pool = sub.add_parser("pool", parents=[common], help="Read or update mining pool config")
    pool_sub = p_pool.add_subparsers(dest="pool_cmd", required=True)
    p_pget = pool_sub.add_parser("get", parents=[common], help="Read global.csv pools from miner")
    p_pget.add_argument("ip")
    p_pget.set_defaults(func=cmd_pool_get)

    p_pset = pool_sub.add_parser("set", parents=[common], help="Set mining pool(s) and algorithm")
    p_pset.add_argument("ip")
    p_pset.add_argument("--algo", required=True, help="Algorithm name (e.g. alep, wala, kaspa, ton)")
    p_pset.add_argument("--pool1", required=True, help="Primary stratum URL")
    p_pset.add_argument("--user1", required=True, help="Primary wallet.worker")
    p_pset.add_argument("--pool2", help="Failover pool 2 stratum URL")
    p_pset.add_argument("--user2", help="Failover pool 2 wallet.worker")
    p_pset.add_argument("--pool3", help="Failover pool 3 stratum URL")
    p_pset.add_argument("--user3", help="Failover pool 3 wallet.worker")
    p_pset.add_argument("--param", default="default", help="Pool parameter profile from config.toml [pool_params]")
    p_pset.add_argument("--extra-args", help="Raw extra miner args overriding --param profile")
    p_pset.add_argument("--pool-idx", type=int, default=0, help="Active pool index for --via-ftp (default 0)")
    p_pset.add_argument("--via-ftp", action="store_true", help="Write global.csv over FTP instead of setPool TCP API")
    p_pset.add_argument("--allow-unknown-algo", action="store_true", help="Allow algo not in config.toml list")
    p_pset.add_argument("--dry-run", action="store_true", help="Validate and print plan without writing")
    p_pset.add_argument("--wait", action="store_true", help="Poll until safe state if loading/checksum")
    p_pset.set_defaults(func=cmd_pool_set)

    # config
    p_cfg = sub.add_parser("config", parents=[common], help="Read/write miner hardware config or init ~/.k10ctl/config.toml")
    cfg_sub = p_cfg.add_subparsers(dest="cfg_cmd", required=True)
    p_cinit = cfg_sub.add_parser("init", parents=[common], help="Create ~/.k10ctl/config.toml (chmod 0600)")
    p_cinit.add_argument("--ftp-user", help="FTP username")
    p_cinit.add_argument("--ftp-pass", help="FTP password")
    p_cinit.add_argument("--api-password", default="", help="Optional AES API password")
    p_cinit.add_argument("--subnet", action="append", help="Default scan subnet(s)")
    p_cinit.add_argument("--miner", action="append", help="Default dashboard miner IP(s)")
    p_cinit.add_argument("--force", action="store_true", help="Overwrite existing config.toml")
    p_cinit.set_defaults(func=cmd_config_init)

    p_cget = cfg_sub.add_parser("get", parents=[common], help="Read setconfig.csv, frequencies, and freq_uplimit.csv")
    p_cget.add_argument("ip")
    p_cget.set_defaults(func=cmd_config_get)

    p_cset = cfg_sub.add_parser("set", parents=[common], help="Set fan/voltage/frequency/thermal limits")
    p_cset.add_argument("ip")
    p_cset.add_argument("--fan", type=int, help="Fixed fan RPM (0..10000)")
    p_cset.add_argument("--fan-auto", action="store_true", help="Enable automatic fan curve")
    p_cset.add_argument("--voltage", type=float, help="Core voltage (0.75..1.20 V)")
    p_cset.add_argument("--freq", type=int, help="Fixed chip frequency MHz (set190InitFreq)")
    p_cset.add_argument("--freq-auto", type=int, help="Adaptive init frequency MHz (set190AutoAdjAllInitFreq)")
    p_cset.add_argument("--algo", help="Algorithm name for freq_uplimit check (defaults to live algo)")
    p_cset.add_argument("--board-temp", type=int, help="Board temp limit C (20..110)")
    p_cset.add_argument("--psu-temp", type=int, help="PSU temp limit C (20..100)")
    p_cset.add_argument("--current-limit", type=int, help="Current limit A (0..180)")
    p_cset.add_argument("--target-temp", type=int, help="Target/adjust temp C (0..90)")
    p_cset.add_argument("--save-mids", action="store_true", help="Send saveMidsFreq to persist mid-band freqs")
    p_cset.add_argument("--i-know-what-im-doing", action="store_true", help="Override freq_uplimit.csv cap")
    p_cset.add_argument("--dry-run", action="store_true", help="Validate and preview without writing")
    p_cset.add_argument("--wait", action="store_true", help="Wait for safe state before writing")
    p_cset.set_defaults(func=cmd_config_set)

    # firmware
    p_fw = sub.add_parser("firmware", parents=[common], help="List, upload, or rollback device firmware")
    fw_sub = p_fw.add_subparsers(dest="fw_cmd", required=True)
    p_fwlist = fw_sub.add_parser("list", parents=[common], help="List installed firmware versions on miner")
    p_fwlist.add_argument("ip")
    p_fwlist.set_defaults(func=cmd_firmware_list)

    p_fwup = fw_sub.add_parser("upload", parents=[common], help="Stage & upload firmware folder/archive (dry-run by default)")
    p_fwup.add_argument("ip")
    p_fwup.add_argument("--dir", required=True, help="Local firmware directory or .7z/.rar/.zip/.tar archive")
    p_fwup.add_argument("--version", help="Override target version directory name")
    p_fwup.add_argument("--overwrite-global", action="store_true", help="Use package global.csv instead of preserving device global.csv")
    p_fwup.add_argument("--no-reboot", action="store_true", help="Do not reboot after switching /app/firmware/current")
    p_fwup.add_argument("--dry-run", action="store_true", help="Preview plan without writing (default)")
    p_fwup.add_argument("--apply", action="store_true", help="Actually upload and activate firmware on the live board")
    p_fwup.add_argument("--wait", action="store_true", help="Wait for safe state before uploading")
    p_fwup.set_defaults(func=cmd_firmware_upload)

    p_fwrb = fw_sub.add_parser("rollback", parents=[common], help="Roll back /app/firmware/current pointer (dry-run by default)")
    p_fwrb.add_argument("ip")
    p_fwrb.add_argument("--to", help="Target firmware version (auto-detects previous from backup if omitted)")
    p_fwrb.add_argument("--no-reboot", action="store_true", help="Do not reboot after updating pointer")
    p_fwrb.add_argument("--dry-run", action="store_true", help="Preview rollback without writing (default)")
    p_fwrb.add_argument("--apply", action="store_true", help="Execute rollback on the live board")
    p_fwrb.add_argument("--wait", action="store_true", help="Wait for safe state before rolling back")
    p_fwrb.set_defaults(func=cmd_firmware_rollback)

    # algo
    p_algo = sub.add_parser("algo", parents=[common], help="List algorithms, burn bitstreams, or poll burn progress")
    algo_sub = p_algo.add_subparsers(dest="algo_cmd", required=True)
    p_alist = algo_sub.add_parser("list", parents=[common], help="List configured algorithms and frequency limits")
    p_alist.add_argument("ip", nargs="?", help="Optional miner IP to merge live freq_uplimit.csv")
    p_alist.set_defaults(func=cmd_algo_list)

    p_aimgs = algo_sub.add_parser("images", parents=[common], help="List .img bitstreams already stored in /app/image/ on miner")
    p_aimgs.add_argument("ip")
    p_aimgs.set_defaults(func=cmd_algo_images)

    p_aburn = algo_sub.add_parser("burn", parents=[common], help="Upload & burn .img bitstream (40-60 min, dry-run by default)")
    p_aburn.add_argument("ip")
    p_aburn.add_argument("--img", help="Path to local .img bitstream file")
    p_aburn.add_argument("--remote", help="Filename of .img already in /app/image/ on miner")
    p_aburn.add_argument("--dry-run", action="store_true", help="Preview plan without writing (default)")
    p_aburn.add_argument("--apply", action="store_true", help="Upload image and start programImgFile")
    p_aburn.add_argument("--no-wait", action="store_true", help="Start burn and detach immediately")
    p_aburn.add_argument("--interval", type=float, default=15.0, help="Progress poll interval seconds (default 15)")
    p_aburn.add_argument("--wait", action="store_true", help="Wait for safe state before starting")
    p_aburn.set_defaults(func=cmd_algo_burn)

    p_aprog = algo_sub.add_parser("progress", parents=[common], help="Check or watch algorithm burn progress")
    p_aprog.add_argument("ip")
    p_aprog.add_argument("--watch", action="store_true", help="Poll until complete")
    p_aprog.add_argument("--interval", type=float, default=15.0, help="Poll interval seconds")
    p_aprog.set_defaults(func=cmd_algo_progress)

    # control
    p_ctrl = sub.add_parser("control", parents=[common], help="Remote control commands (start/stop/reboot/flash-led/...)")
    p_ctrl.add_argument(
        "action",
        choices=[
            "start",
            "stop",
            "reboot",
            "flash-led",
            "led-off",
            "allow-load",
            "forbid-load",
            "check-algo-crc",
            "check-golden-crc",
            "update-chip-num",
            "set-network",
            "set-remark",
        ],
    )
    p_ctrl.add_argument("ip")
    p_ctrl.add_argument("--new-ip", help="New static IP (for set-network)")
    p_ctrl.add_argument("--gateway", help="Gateway IP (for set-network)")
    p_ctrl.add_argument("--netmask", help="Netmask (for set-network)")
    p_ctrl.add_argument("--dns", help="Optional DNS server (for set-network)")
    p_ctrl.add_argument("--remark", help="New remark text (for set-remark)")
    p_ctrl.add_argument("--dry-run", action="store_true", help="Preview without sending")
    p_ctrl.add_argument("--wait", action="store_true", help="Wait for safe state before sending")
    p_ctrl.set_defaults(func=cmd_control)

    # backup / backups / restore
    p_bak = sub.add_parser("backup", parents=[common], help="Snapshot device configs & current pointer")
    p_bak.add_argument("ip")
    p_bak.add_argument("--note", default="", help="Optional backup note")
    p_bak.set_defaults(func=cmd_backup)

    p_baks = sub.add_parser("backups", parents=[common], help="Manage local config backups")
    baks_sub = p_baks.add_subparsers(dest="backups_cmd", required=True)
    p_blist = baks_sub.add_parser("list", parents=[common], help="List saved backups")
    p_blist.add_argument("ip", nargs="?", help="Optional miner IP filter")
    p_blist.set_defaults(func=cmd_backups_list)

    p_rest = sub.add_parser("restore", parents=[common], help="Restore backed-up configs (dry-run by default)")
    p_rest.add_argument("ip")
    p_rest.add_argument("--backup", default="latest", help="Backup timestamp, path, or 'latest'")
    p_rest.add_argument("--restore-pointer", action="store_true", help="Also restore /app/firmware/current pointer")
    p_rest.add_argument("--dry-run", action="store_true", help="Preview restore without writing (default)")
    p_rest.add_argument("--apply", action="store_true", help="Write restored files to miner")
    p_rest.add_argument("--wait", action="store_true", help="Wait for safe state before writing")
    p_rest.set_defaults(func=cmd_restore)

    # serve
    p_srv = sub.add_parser("serve", parents=[common], help="Start local web telemetry dashboard + SQLite poller")
    p_srv.add_argument("--host", help="Bind host (default 127.0.0.1)")
    p_srv.add_argument("--port", type=int, help="Bind port (default 8510)")
    p_srv.add_argument("--miners", help="Comma-separated miner IPs to monitor")
    p_srv.add_argument("--interval", type=int, help="Poll interval in seconds (default 10)")
    p_srv.add_argument("--db", help="SQLite database path (default ~/.k10ctl/history.db)")
    p_srv.set_defaults(func=cmd_serve)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not hasattr(args, "json"):
        args.json = False
    if not hasattr(args, "config"):
        args.config = None

    try:
        cfg = load_config(args.config)
        return int(args.func(args, cfg))
    except BrokenPipeError:
        return 0
    except (
        ConfigError,
        ProtocolError,
        FtpError,
        FirmwareError,
        BurnError,
        AesError,
        ValidationError,
        FileNotFoundError,
        ValueError,
    ) as exc:
        if args.json:
            _emit_json({"error": str(exc), "type": type(exc).__name__})
        else:
            print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
