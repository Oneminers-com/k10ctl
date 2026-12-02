# k10ctl — macOS Replacement for SuperScalar K10Tool

Native macOS CLI and local web telemetry dashboard for **SuperScalar K10** (K10-G1 / Clouder `CRS10` platform) FPGA miners. Zero Windows dependencies, zero third-party Python runtime dependencies (pure Python 3.11+ stdlib).

## Features

- **Discovery (`k10ctl scan`)**: UDP 5510 broadcast (`are you crs10 miner?` to `255.255.255.255` + directed `<subnet>.255`) with automatic concurrent TCP 5511 subnet sweep fallback (for VPN / routed links).
- **Live Telemetry (`k10ctl status`)**: Polls `getMngStatus` (`:5511`), per-hashboard `getMinerStatus` (`:5512–5514`), and per-chip frequency registers. Renders defensively for partial/unassembled hardware and tolerates unknown keys and variable chip array lengths.
- **Pool & Hardware Config (`pool`, `config`)**: Reads/writes `global.csv`, `setPool`, `setconfig.csv`, fan RPM/auto, core voltage, fixed & adaptive frequencies, and thermal/current thresholds.
- **Firmware Management (`firmware list|upload|rollback`)**: Staged pure-FTP upload (no `systemcmd|` shell writes), validates ARM ELF binaries, preserves per-device calibration/config files (`chipid.csv`, `unbind_s*.csv`, `setconfig.csv`, `global.csv`), verifies remote file sizes before activating `/app/firmware/current`, and supports instant pointer rollback.
- **Algorithm Bitstream Burn (`algo list|burn|progress`)**: Uploads `.img` to `/app/image/`, triggers `programImgFile`, and polls `getPrgProgress` cancel-safely across the 40–60 minute burn window.
- **Local Telemetry Dashboard (`k10ctl serve`)**: Self-contained dark-mode web UI, SQLite WAL history (30-day retention, 1-minute chart rollups), state timeline, per-board 12-chip drill-down, alert engine + macOS Notification Center alerts, and Prometheus `/metrics`.
- **`--json` on every command** for clean scripting and automation.

## Safety Architecture

1. **Read-only by default**: `scan`, `status`, `pool get`, `config get`, `firmware list`, `algo progress`, and dashboard polling never write to the device.
2. **State guard**: Write operations refuse to run while `getMngStatus.process` is `loading`, `checksum` (`正在校验SD卡数据`), or `programming` (pass `--wait` to poll safely until `mining`/`stopping`).
3. **Frequency cap**: Frequency writes are capped against the miner's live `freq_uplimit.csv` (merged with `~/.k10ctl/config.toml`) unless `--i-know-what-im-doing` is explicitly passed.
4. **Automatic pre-write backup**: Before any mutation, `k10ctl` snapshots `/app/firmware/current` and active config files into `~/.k10ctl/backups/<ip>/<timestamp>/`.
5. **Dry-run by default for high-impact writes**: `firmware upload`, `firmware rollback`, `algo burn`, and `restore` run in dry-run preview mode unless `--apply` is explicitly supplied.
6. **No hardcoded credentials**: FTP credentials live exclusively in `~/.k10ctl/config.toml` (`chmod 0600`) or environment variables (`K10CTL_FTP_USER`, `K10CTL_FTP_PASS`).
7. **Zero write `systemcmd|`**: The protocol client blocks all `systemcmd|` commands except strictly whitelisted read-only `ls`/`cat` under `/app`.

## Installation (macOS arm64 / Python 3.11+)

Zero third-party dependencies — works completely offline:

```bash
git clone https://github.com/Oneminers-com/k10ctl.git
cd k10ctl
# Option A: run directly via the bundled executable
./bin/k10ctl --version

# Option B: link onto PATH (e.g. ~/.local/bin)
ln -sf "$(pwd)/bin/k10ctl" ~/.local/bin/k10ctl
k10ctl --version

# Option C: install into a virtualenv (with pip/uv)
uv pip install -e .
```

## Quick Start

1. **Initialize `~/.k10ctl/config.toml`** (prompts for FTP credentials, writes `chmod 0600`):
   ```bash
   k10ctl config init --subnet 192.168.1.0/24 --miner 192.168.1.50
   ```
   Or copy `config.example.toml` to `~/.k10ctl/config.toml` and `chmod 600 ~/.k10ctl/config.toml`.

2. **Discover your board**:
   ```bash
   k10ctl scan
   k10ctl scan --subnet 192.168.1.0/24 --json
   ```

3. **Watch live telemetry**:
   ```bash
   k10ctl status 192.168.1.50
   k10ctl status 192.168.1.50 --watch --json
   ```

4. **Start the local web dashboard**:
   ```bash
   k10ctl serve --miners 192.168.1.50 --port 8510
   # Open http://127.0.0.1:8510  |  Prometheus: http://127.0.0.1:8510/metrics
   ```

See [USAGE.md](USAGE.md) for the complete command reference and [docs/TROUBLESHOOTING.md](docs/TROUBLESHOOTING.md) for recovery procedures.

## Research Notes

The reverse-engineering notes behind this tool live in [`docs/`](docs/):

- [`docs/PROTOCOL.md`](docs/PROTOCOL.md) — full wire protocol (discovery, manager/miner JSON API, FTP layout)
- [`docs/research/FINDINGS.md`](docs/research/FINDINGS.md) — hardware & software architecture, config file formats, operating states
- [`docs/research/HARDWARE-BRINGUP.md`](docs/research/HARDWARE-BRINGUP.md) — assembly, power, fans, first boot, firmware/algorithm flashing
- [`docs/research/probe.py`](docs/research/probe.py) — minimal read-only probe script (stdlib only)

## Testing

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -v
```

## Security & Legal Note

By default, the Clouder CRS10 firmware exposes unauthenticated plaintext TCP (`5511–5514`) and FTP (`21`) APIs. Always keep K10 miners on an isolated LAN/VLAN. The reverse-engineering documentation and interoperability tooling in this repository are intended for operating and maintaining hardware you own.

This project is not affiliated with or endorsed by SuperScalar or Clouder. It contains **no vendor firmware, algorithm images, binaries or decompiled source** — obtain those from the vendor.
