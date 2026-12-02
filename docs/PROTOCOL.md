# SuperScalar K10 / Clouder CRS10 — Wire Protocol (REVERSED)

> Source: decompiled `K10Tool_020364.exe` (ILSpy; decompiled source is not distributed).
> Confidence: **certain** for everything below — this is the tool's actual code,
> not guesswork.
>
> **LIVE-VERIFIED 2026-11-24** against the actual control board at
> `192.168.1.50`: UDP/AC not needed, `getMngStatus` on 5511 ✅,
> FTP `clouder`/`qweclouder` ✅, `/app` layout ✅. Live board runs
> `s212a_v2` / manager 8.8.0, `s10_type: 2`, algo `alep`, process `stopping`
> (no hashboards attached). Extra fields seen live: `manager_ver`,
> `file_version`, `disk_info`, `remark`. Hashboard chips identify as
> **CR600** (`cr600_ver` field; CR600/CR190 = Clouder chip family).

## 0. Model mapping

The tool's UI model `K10` (also K9, K11) maps to internal model string **`CRS10`**
(`FormLogin.btnLoginOk_Click`). The miner identifies the family in its UDP reply
with the string **`cloudersemi`**. Platform user on the Pi: `clouder`
(`chown clouder.clouder` calls), default FTP password **`qweclouder`**
(referenced in `FormLogin`).

## 1. Endpoints

| Port | Proto | Role |
|---|---|---|
| **5510/udp** | discovery | tool broadcasts, miner replies (contains `cloudersemi`) |
| **5511/tcp** | manager API | all control commands (JSON responses) |
| **5512/tcp** | miner API | hashboard-1 miner status |
| **5513/tcp** | miner API | hashboard-2 miner status |
| **5514/tcp** | miner API | hashboard-3 miner status |
| **21/tcp** | FTP | file upload (firmware, images, global.csv) — user `clouder` / `qweclouder` |

## 2. Discovery (UDP 5510)

1. Tool binds UDP `0.0.0.0:5510` (plus a second socket on its local IP:5510).
2. Broadcasts ASCII payload to `255.255.255.255:5510`:
   - K10 (CRS10): **`are you crs10 miner?`**
   - (other families: `are you miner?` / `are you 027 miner?` / `are you k103 miner?` …)
3. Collects replies for ~1 s; a reply is valid if it contains `cloudersemi`
   and source ≠ own IP. Miner IP = reply source address.

## 3. Command API (TCP 5511, and 5512–5514 for miner status)

Framing — dead simple, one command per connection
(`Miner_Utility.SendApi`):

```
connect → send(ASCII command UTF-8) → sleep 10 ms → recv (≤1 MiB) → close
```

Response is JSON; strip everything after the first balanced `{…}`
(`CheckJosonFormat`). Optional AES layer (only if `setApiPassword` was used on
the device): payload = `AESEncryption(cmd, apiPassword, IV=zero)` both ways
(`AESEncryption` class in the decompiled tool).

### 3.1 Commands (manager :5511)

| Command string | Reply | Purpose |
|---|---|---|
| `getMngStatus` | big JSON (§3.3) | all manager/board telemetry |
| `restart` | `{"result":"true"}` | start mining (run manager flow) |
| `stop` | `{"result":"true"}` | stop mining |
| `reboot` | `{"result":"true"}` | reboot the Raspberry Pi |
| `loadImage` | `{"loadimage":bool}` | "Allow loading algorithm" |
| `notLoadImage` | `{"notloadimage":bool}` | forbid loading |
| `programImgFile\|/app/image/xx.img` | `{"result":"true"}` | start algorithm burn (40–60 min) |
| `getPrgProgress` | `{"progress":<int>}` | burn progress % |
| `updateChipNum` | `{"result":bool}` | chip count update |
| `checkGoldenCrcValue` | `{"checkgoldencrcvalue":bool}` | golden image CRC check |
| `checkAlgoCrcValue` | `{"checkalgocrcvalue":bool}` | algorithm image CRC check |
| `getFileVersion\|ver\|crc\|len\|type` | `{"getfileversion":bool}` | announce file version |
| `ledCrtl` / `ledClose` | `{"result":"true"}` | blink LEDs on/off |
| `setNetwork\|ip/gw/mask[/dns]` | `{"result":…}` | static IP config |
| `setApiPassword` | `{"result":…}` | enable AES API layer |
| `systemcmd\|<any shell cmd>` | `{"result":"<stdout>"}` | **arbitrary shell on the Pi** |
| `setPool\|…` / `setPoolnum\|…` | `{"result":"<applied>"}` | pool config (echo on success) |
| `set190InitFreq\|<M>` | `{"result":"<applied>"}` | fixed frequency |
| `set190AutoAdjAllInitFreq\|<M>` | `{"result":"<applied>"}` | adaptive frequency |
| `get190InitFreq` / `get190AutoAdjInitFreq` / `get190AutoAdjustMode` | value | frequency reads |
| `saveMidsFreq` | | persist mid-band frequencies |
| `setFanSpeed\|<rpm>` | `{"result":"<applied>"}` | fixed fan RPM |
| `setAutoFanSpeed\|true` | | auto fan curve |
| `setVoltage\|<V>` | `{"result":"<applied>"}` | core voltage (e.g. 0.80) |
| `setCurThreshold\|<A>` | | current limit |
| `setTemperThreshold\|…` / `setAdjTemper\|…` | | temp thresholds |
| `setBoardTmpThreshold\|…` / `setPwrTmpThreshold\|…` | | board/PSU temp limits |
| `setMaxHashError\|…` | | hash-error tolerance |

Success convention for `set*`: `result` **echoes the applied value**; the tool
compares echo vs. requested to detect failure.

### 3.2 Miner status (TCP 5512/5513/5514 — one per hashboard)

Command `getMinerStatus` → JSON keys: `algo`, `hashrate_avg`, `hashrate_cur`,
`realrate`, `solved`, `accepted`, `rejected`, `diff`, `uptime`, `temper`
(per-chip temp array), `hash_error`, `hash_error_percent`.

### 3.3 `getMngStatus` JSON schema (CRS10 branch — the K10 path)

Manager: `version`, `fpga_num`, `fpga_close_num`, `remark`, `img_version`,
`system_uptime`, `miner_restart_times`, `error`, `miner_exit_reason`,
`process` (`loading`/`mining`/`stopping`/`programming`…), `golden_error`,
`baudrate`, `current_pool`, `current_pool_str`, `miner_uart_err`,
`miner_timeout_err`, `golden_version`, `frequencies`,
CRS10 extras: `s10_type`, `cr600_ver`, `hashrates_miner`,
`hashrates_miner_native`, `fan` (both fans), `board0temp1/2`, `board1temp1/2`,
`board2temp1/2`, `power_temp`, `power_temp1/2`, `power_voltage`,
`power_voltage1/2`, `power_current`, `power_current2/3`, `boardavgtemper`,
`algo`, `hash_error_percent`, `rejected_pi`, `temper`.

## 4. File transfer — FTP (port 21)

`Miner_Utility.FtpInit`: logs into the Pi's FTP server with the credentials
from the login form (defaults: user **`clouder`**, password **`qweclouder`**),
root working dir `/app`.

| Operation | Remote path |
|---|---|
| Firmware upload | `/app/firmware/<version>/` (whole folder: `manager`, `miner`, CSVs, `ff*.img`) |
| Activate firmware | write `/app/firmware/current` pointer, then `systemcmd\|cp/mv/chown clouder.clouder` |
| Algorithm image | `/app/image/xx.img` → then `programImgFile\|/app/image/xx.img` |
| Pool config | `/app/firmware/<current>/global.csv` (get & put) |
| Housekeeping | `systemcmd\|rm -rf …`, `mv …`, `df -h`, `ls -l …/manager` (size check) |

## 5. Security notes

- By default **everything is plaintext and unauthenticated** — anyone on the
  LAN gets `getMngStatus` and, worse, **`systemcmd` = remote shell** on the Pi.
  Keep the miner on an isolated LAN/VLAN. The API password only AES-wraps the
  TCP API (zero IV, key from password — see AESEncryption.cs).
- FTP to the Pi with default creds `clouder`/`qweclouder`.
- No signature checks on firmware upload — the Pi runs whatever `manager`/
  `miner` binaries are dropped in `/app/firmware/<ver>` (chmod +x in start.sh).

## 6. Fan control architecture (from `manager` strings)

- Fans = **standard 4-pin PWM**; control board drives the **PWM signal via
  sysfs** (`/sys/class/pwm/pwmchip0/pwm0/{period,duty_cycle,enable}`) and reads
  **both fans' tach** (`fan1_ok`, `fan2_ok`, `fan_low_close_serial`,
  `fan speed alarm!` → mining stops on fan fail/low speed).
- Fan **power comes from the PSU harness, not through the PWM pin** — the
  controller only sources the control signal (mA). The realistic overload risk
  is wiring fan +12 V through a board header; with the stock harness that
  doesn't happen.
- `Set_Fanspeed: 3000` (RPM) default; `setFanSpeed|<rpm>` and
  `setAutoFanSpeed|true` for the auto curve.

## 7. Implications for the Mac replacement tool

- A complete client is ~200 lines: UDP discovery + one-shot TCP JSON calls +
  FTP (curl/ftplib). No Windows needed, ever.
- Firmware upload = FTP folder push + `current` pointer + `restart`.
- Algorithm burn = FTP image to `/app/image/xx.img` + `programImgFile|…`,
  poll `getPrgProgress`.
- Telemetry = poll `getMngStatus` + `getMinerStatus` ×3, render.
