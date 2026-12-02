# SuperScalar K10 — Architecture Findings

> Compiled 2026-11-24 from the official Quick Start Guide v1.0.8, the K10_G1_WALA
> release package (s226d_v2 firmware + waglayla image), K10Tool 020364/020369
> and web sources. Reference unit: **K10-G1**.

## 1. Machine identity

| Item | Value |
|---|---|
| Product | SuperScalar K10 — multi-algorithm **FPGA** miner (not ASIC) |
| Our variant | K10-G1 (others: K10-X1, K10-X, K10-G) |
| Platform | "Clouder" (云间) OEM platform — shared with **ColEngine P2**; K10Tool is a rebrand of *ClouderNetworkTool* |
| Hashboards | 3 (S1/S2/S3), 12 FPGA chips total, 2 SD cards hold algorithm images |
| Cooling | 2 × 120 mm front fans (12 V PWM, high-RPM class), fan control cable → control board |
| Power | **Built-in PSU** (grey box w/ own fan, "SuperScalar K10" label); 19 power connectors across hashboards + control board; wall draw 1.3–2.6 kW depending on algo/freq; needs 200–240 V AC (~8–11.5 A @230 V) |
| K10-G1 reference numbers | ALPH 45 Gh/s @1767 W · RXD 27 Gh/s @1424 W · NTL 38.9 Gh/s @1798 W |

## 2. Control-board software stack (verified from package files)

```
/etc/init.d/start.sh
 └─ /app/firmware/current → firmware dir (symlink or text pointer)
     ├─ manager      ARM ELF, C, NOT STRIPPED, links OpenSSL 1.0 (AES), jansson (JSON)
     ├─ miner        ARM ELF, Rust, cgminer-style, stratum + JSON API
     ├─ global.csv   pool config as RAW miner CLI args + algo + limits
     ├─ setconfig.csv, freq_uplimit.csv, up_frequence_config.csv
     └─ (optional: miner_server, xdag, veo_miner, top.sh)
```

Key facts (evidence: vendor package `K10_G1_WALA/firmware/s226d_v2/`):

- Control board = **32-bit ARM Linux (armhf)**, Pi-style SBC: uses `/sys/class/gpio`
  with **BCM pin numbering**; GPIO 2 = FPGA reset, GPIO 3 = FPGA power-enable.
- `manager` runs with `-d /dev/ttyS1` → talks to hashboards over **UART**; sets
  chip **voltage via I2C** (default 0.80 V), monitors current (limit 180),
  board temp (60 °C), PSU temp (90 °C), fan RPM (3000 default).
- `miner` exposes a **built-in API on 0.0.0.0:5512** (`-b/--api-bind`),
  `--api-remote` enables remote control. Stratum pools are passed as plain
  `-o/-u/-p` arguments (see `global.csv`).
- API auth exists: `/app/firmware/.password`, `get/set_api_password`,
  "api password is the default" message in `manager`.
- **No signing/secure boot observed** — firmware update pushes plain shell +
  ELFs; `start.sh` chmods and runs whatever is in the firmware dir.

## 3. Algorithm images (bitstreams)

- Located in `image/<algo>_<ver>_<platform>_<cores>_<freq>_<tim>/<8-hex>.img`
  (ours: `waglayla_13_s10sg1_10core_350Mhz_tim_0p4/0b391102.img`, 63 MB).
- **AES-CBC encrypted** (`AES_cbc_encrypt`, `AES_set_decrypt_key` in manager),
  decryption key passed as a numeric CLI arg: `--odo-img-key %ld`.
- **Chip-ID bound**: `chipid.csv` on device, `IsChipIdMatch` check; support
  remakes images per machine (that's why they asked for chipid.csv + SN).
- Small `ff1010b7.img` / `ff1011b7.img` (3.5 MB) in firmware dir — likely
  board-side loader/MCU images, role not fully confirmed.
- Burn to SD takes **40–60 min** ("programming" state). Some algos (OdOcrypt)
  expire every ~10 days by design.
- `.img` files are *not* a public bitstream format (libmagic misidentifies
  them as SGI binaries → proprietary container).
- FPGA vendor/part: **unknown** — read chip markings on the hashboards to ID.

## 4. K10Tool (the thing we're replacing) — REVERSED ✅

- C# **.NET WinForms** app; decompiled with ILSpy (source not distributed).
  Complete wire protocol documented in **[`../PROTOCOL.md`](../PROTOCOL.md)**.
- Control board is a **Raspberry Pi** running an FTP server (user `clouder`,
  default password `qweclouder`) — that's why WinSCP/PuTTY ship with the tool.
- Protocol: UDP 5510 discovery (`are you crs10 miner?` → reply contains
  `cloudersemi`), TCP 5511 manager JSON API (one ASCII command per
  connection), TCP 5512/5513/5514 per-hashboard miner status, FTP 21 for
  firmware/image/global.csv upload.
- `systemcmd|<shell>` = **arbitrary remote shell** on the Pi, plaintext by
  default. Keep the miner on an isolated LAN.
- Model mapping: UI "K10" → internal "CRS10".
- Tool config: `config/algo.csv`, `config/param.csv`, `config/login.csv`.

## 5. Operating states & timings (from official guide)

| State | Meaning | Duration |
|---|---|---|
| 正在校验SD卡数据 (SD checksum) | verifying SD image data | 4–5 min |
| loading | loading algorithm data | 10–12 min |
| mining | normal operation | — |
| stopping | halted / abnormal | — |
| programming | burning algorithm image | 40–60 min |

- **Never push config or burns during checksum/loading** — wait for mining/stopping.
- Power-on → mining ≈ 15 min total.
- Pool config failure fix: Remote Control → "Allow Loading Algorithm" → OK.
- Worker name is auto-derived from IP suffix (192.168.99.34 → worker 099034).
- On-board buttons: **Report IP** (protruding), **Reset IP→DHCP** (concave).
- Network: DHCP by default; **do not use PoE switch ports**; tool and miner
  must be same L2 (router Wi-Fi vs wired are different LANs).

## 6. Config file reference (what the replacement tool must write)

`global.csv` (pool entries = raw miner args):
```
pool,string,-o stratum+tcp://host:port -u WALLET.worker -p x -J 1000 --pool_type icemining ...,0
pool_idx,int,0,0
algo,string,ton,0
retries,int,3,0 / timeout,int,1000,0 / max_reject,int,40,0
max_temp,int,60,0 / debug,bool,TRUE,0 / log,bool,TRUE,0 / load_image,bool,FALSE,0
```

`setconfig.csv`: `Set_Fanspeed: 3000`, `Set_Voltage: 0.80`, `SetBoardTmp: 60`,
`Set_PwrTmp: 90`, `Set_i_limit: 180`, `Set_temper_target: 35`, `Set_ChipIdFlag: 0`, `ignoreI2c1:0`

`freq_uplimit.csv` (algo, up-limit, default, voltage):
```
alep,360,350,0.80   karlsen,340,320,0.80   rxd,320,300,0.80
blake3,420,400,0.80 kaspa,380,370,0.80     ton,360,340,0.80
odocrypt,280,260,0.80   wala,260,240,0.80
```

## 7. Payback snapshot (rough, 2026-11)

- Wall draw ≈ 1.4–1.8 kW typical → at ~$0.25/kWh residential power that's
  **~$8–10/day in electricity** alone.
- Current Kryptex revenue estimates for K10 algos were ~$5/day gross on a good
  day, and their after-power figures were negative at residential rates
  (data stale/volatile — recheck on the day).
- Conclusion: at home on residential power this box is very likely **cash-flow
  negative today**; payback only works with cheap (< $0.08/kWh) power or a hot
  new algorithm bitstream. Treat it as a tinkering/FPGA-hacking platform first,
  miner second.

## 8. Open questions

1. ~~Wire protocol~~ ✅ answered — see [`../PROTOCOL.md`](../PROTOCOL.md) (decompiled, high confidence).
2. ~~`:5512` dialect~~ ✅ JSON, same framing as 5511 (`getMinerStatus`).
3. ~~SSH?~~ FTP:21 confirmed as the file path (`clouder`/`qweclouder`); SSH untested.
4. ~~FPGA family~~ → **CR600** (Clouder chip family, per `cr600_ver` in live
   telemetry); exact part marking on hashboards still worth reading.
5. `.img` container layout + key storage location on device (proc cmdline? config?).
6. What `ff*.img` files update (loader? MCU?).
7. Fan wiring on the harness (which pins carry 12 V vs PWM/tach) — verify
   with multimeter before wiring replacement fans.

## 8b. Live board inventory (2026-11-24, board at 192.168.1.50) ✅

- Manager: `s212a_v2`, manager_ver `8.8.0`, s10_type 2, algo `alep`,
  process `stopping`, baudrate 115200, remark `0501-新V2` ("May-01 new V2 board").
- Boot errors (all expected without hashboards/fans): serial 1/2/3 power-on
  fail, CR600 version read fail, **fan 1 + fan 2 abnormal**, read 0x24 error.
- `/app/firmware/`: 9 versions (s203_v2 … s212a_v2); `current` → **s212a_v2**.
- `/app/image/`: **five per-device algorithm images** already on the board:
  `b904105b`, `b9061064`, `d8331164`, `e8091005`, `f8041064` (.img, 53–57 MB,
  dated 2023) + `odo_image/`. The WALA `0b391102.img` is not yet uploaded.
- Miner ports 5512–5514 refused (no `miner` process without hashboards) — normal.

## 8a. Fan control architecture (from `manager` strings) ✅

- Fans are standard **4-pin PWM**; control board outputs PWM via sysfs
  (`/sys/class/pwm/pwmchip0/pwm0/duty_cycle`) and reads **both fans' tach**.
- On fan fail/low speed: `fan speed alarm!`, `fan_low_close_serial` →
  **mining stops automatically**. Both fans must report sane RPM.
- Fan power comes from the PSU harness; the board only drives the signal
  line — so a normal 12038-class fan (2–3.5 A) does not endanger the
  controller as long as +12 V stays on the PSU wires, not a board header.
- Control: `setFanSpeed|<rpm>` (default 3000), `setAutoFanSpeed|true`.

## 9. Source materials

Vendor files referenced above (Quick Start Guide v1.0.8, `K10_G1_WALA` firmware +
image package, K10Tool 020364/020369) are **not included in this repository** —
obtain them from SuperScalar support or the official firmware mirror.
The read-only probe used during research is [`probe.py`](probe.py).
