# k10ctl Usage Reference

All subcommands accept `--json` (before or after the subcommand) and `--config <path>`.

## 1. Configuration (`~/.k10ctl/config.toml`)

```bash
# Interactive setup (creates ~/.k10ctl/config.toml with mode 0600)
k10ctl config init --subnet 192.168.1.0/24 --miner 192.168.1.50

# Non-interactive setup
k10ctl config init --ftp-user clouder --ftp-pass '<password>' --miner 192.168.1.50
```

Algorithms and default frequency limits live in `[algos]` / `[algos.limits]` inside `~/.k10ctl/config.toml` (not hardcoded in code), so new algorithms (e.g. `kaspa`, `wala`) can be added without modifying `k10ctl`.

Optional AES API encryption (`setApiPassword`): set `[api].password` in `config.toml` or `K10CTL_API_PASSWORD` only if you enabled an API password on the board.

## 2. Discovery & Telemetry

```bash
# UDP 5510 broadcast + TCP 5511 sweep across configured subnet(s)
k10ctl scan
k10ctl scan --subnet 192.168.1.0/24 --json

# Single snapshot (manager :5511 + hashboards :5512-5514 + chip freqs)
k10ctl status 192.168.1.50
k10ctl status 192.168.1.50 --json

# Continuous live watch (table or NDJSON stream)
k10ctl status 192.168.1.50 --watch --interval 5
k10ctl status 192.168.1.50 --watch --json
```

## 3. Pools

```bash
# Read current global.csv pools
k10ctl pool get 192.168.1.50
k10ctl pool get 192.168.1.50 --json

# Preview pool change (dry-run)
k10ctl pool set 192.168.1.50 \
  --algo wala \
  --pool1 stratum+tcp://pool.example.com:3333 \
  --user1 WALLET.001 \
  --param default \
  --dry-run

# Apply pool change via setPool TCP API (backs up first, verifies echo)
k10ctl pool set 192.168.1.50 \
  --algo alep \
  --pool1 stratum+tcp://de.alephium.herominers.com:1199 \
  --user1 WALLET.001 \
  --wait

# Or write global.csv directly via FTP
k10ctl pool set 192.168.1.50 --algo alep --pool1 ... --user1 ... --via-ftp
```

## 4. Hardware Configuration (Fan, Voltage, Frequency, Thresholds)

```bash
# Read setconfig.csv, frequency mode, chip freqs, and freq_uplimit.csv
k10ctl config get 192.168.1.50
k10ctl config get 192.168.1.50 --json

# Dry-run config changes
k10ctl config set 192.168.1.50 --fan 3500 --voltage 0.80 --freq 340 --dry-run

# Apply config changes (enforces freq_uplimit.csv cap + state guard + pre-write backup)
k10ctl config set 192.168.1.50 --fan-auto --board-temp 60 --psu-temp 90 --current-limit 180

# Override freq_uplimit.csv explicitly (use with caution)
k10ctl config set 192.168.1.50 --freq 380 --i-know-what-im-doing

# Persist adaptive mid-band frequencies
k10ctl config set 192.168.1.50 --save-mids
```

## 5. Firmware Upload & Rollback

```bash
# List installed firmware versions & active /app/firmware/current pointer
k10ctl firmware list 192.168.1.50

# Dry-run firmware upload (default! Validates ELFs, checks state, lists preserved files)
k10ctl firmware upload 192.168.1.50 --dir "/path/to/K10_G1_WALA/firmware/s226d_v2"

# Execute staged upload + size verification + pointer swap + reboot (requires explicit --apply)
k10ctl firmware upload 192.168.1.50 --dir "/path/to/K10_G1_WALA/firmware/s226d_v2" --apply

# Dry-run rollback to previous firmware
k10ctl firmware rollback 192.168.1.50 --to s212a_v2

# Execute rollback
k10ctl firmware rollback 192.168.1.50 --to s212a_v2 --apply
```

## 6. Algorithm Bitstream Burn (40–60 min)

```bash
# List configured algorithms and frequency/voltage limits (optionally merged with live board)
k10ctl algo list 192.168.1.50

# Dry-run burn plan (default)
k10ctl algo burn 192.168.1.50 --img path/to/0b391102.img

# Upload & start burn (Ctrl-C safely detaches local polling without stopping the device burn)
k10ctl algo burn 192.168.1.50 --img path/to/0b391102.img --apply

# Resume polling progress anytime
k10ctl algo progress 192.168.1.50 --watch
```

## 7. Remote Control

```bash
k10ctl control flash-led 192.168.1.50
k10ctl control led-off 192.168.1.50
k10ctl control start 192.168.1.50
k10ctl control stop 192.168.1.50
k10ctl control reboot 192.168.1.50
k10ctl control allow-load 192.168.1.50
k10ctl control forbid-load 192.168.1.50
k10ctl control check-algo-crc 192.168.1.50
k10ctl control check-golden-crc 192.168.1.50
k10ctl control update-chip-num 192.168.1.50
k10ctl control set-remark 192.168.1.50 --remark "K10-G1-bench"
k10ctl control set-network 192.168.1.50 --new-ip 192.168.1.50 --gateway 192.168.1.1 --netmask 255.255.255.0 --dns 1.1.1.1 --dry-run
```

## 8. Backup & Restore

```bash
# Manual snapshot
k10ctl backup 192.168.1.50 --note "before reassembly"

# List backups
k10ctl backups list 192.168.1.50

# Dry-run / apply restore
k10ctl restore 192.168.1.50 --backup latest
k10ctl restore 192.168.1.50 --backup latest --apply
```

## 9. Telemetry Dashboard (`k10ctl serve`)

```bash
k10ctl serve --host 127.0.0.1 --port 8510 --miners 192.168.1.50 --interval 10
```

Endpoints:
- `http://127.0.0.1:8510/` — Web dashboard UI
- `http://127.0.0.1:8510/api/miners` — Overview JSON
- `http://127.0.0.1:8510/api/miners/<ip>/status` — Latest full telemetry
- `http://127.0.0.1:8510/api/miners/<ip>/history?range=24h` — 1-min rolled-up metrics
- `http://127.0.0.1:8510/api/miners/<ip>/states?range=24h` — State transition timeline
- `http://127.0.0.1:8510/api/events` — Alerts & event log
- `http://127.0.0.1:8510/api/health` — Poller & SQLite health stats
- `http://127.0.0.1:8510/metrics` — Prometheus metrics
