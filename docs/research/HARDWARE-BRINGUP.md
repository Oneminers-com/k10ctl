# SuperScalar K10-G1 — Rebuild & Bring-up Plan

Machine: **SuperScalar K10-G1** (multi-algorithm FPGA miner)
Sources: official Quick Start Guide v1.0.8, SuperScalar support e-mail 2025-01-21, archived superscalar.io product page.

---

## 1. What the machine is

- Vertical tower FPGA miner, aluminum chassis, ~31 × 13 × 18 cm, ~10 kg
- **3 hashboards** (S1 / S2 / S3), 1 control board, **2 SD cards** (algorithm storage)
- **2 × 120 mm front fans** (stacked vertically), PSU built into the chassis (grey box at rear with its own small fan)
- Factory variants: K10-G, K10-X, **K10-G1** (yours), K10-X1
- K10-G1 factory ratings: ALPH 45 GH/s @ 1767 W · RXD 27 GH/s @ 1424 W · WALA 25.3 GH/s @ ~1450 W
- **Per SuperScalar support (Jan 2025): the newest algorithm they shipped for K10 is WALA (Waglayla)** — that's the package you have (`K10_G1_WALA`, firmware `s226d_v2`)

## 2. Assembly checklist (in this order)

1. Mount the 3 hashboards (S1/S2/S3) in the chassis slots.
2. Connect the 3 ribbon (flat) cables: hashboard top → control board. They must click in fully, not loose.
3. Check **both SD cards** are inserted and did not pop out (they live at the top of the board stack). If they were lost during disassembly → not fatal, algorithm can be re-burned (see §6), but you need the `.img` file you have.
4. Connect **all 19 power connectors** (PCIe-style 6-pin, yellow/black harness) — every socket on the hashboards **and** the control board. Count them: 19. One loose plug = board doesn't init.
5. Connect the **fan control cable** to the control board (white connector, red/yellow/blue-black/white wires).
6. Mount the 2 front fans.
7. Ethernet from control board → your router/switch. **Never a PoE port** (guide explicitly warns this).

## 3. Power

- The **PSU is built into the chassis** — you don't buy an external 2 kW unit. Check that the grey PSU box is still mounted in your chassis and that its harness with the 19 connectors is there. If the PSU box itself is gone, stop — sourcing the original (support@superscalar.io / spare-parts vendors) is the only clean option, the harness is proprietary.
- Wall power: **200–240 V AC required** (standard EU 230 V is perfect). Draw at WALA settings ≈ 1.45 kW → ~6.5 A @ 230 V; worst case algo ≈ 1.8 kW → ~8 A.
- Use a dedicated socket, C13/C14-class AC cable rated ≥10 A (1.5 mm² H05VV-F), ideally its own breaker — don't share the circuit with heaters/kettles.
- 110–125 V (US-style) circuits cannot run this machine.

## 4. Fans

- 2 × **120 × 120 × 38 mm ("12038"), 12 V DC, 4-pin PWM**, high-speed server class. The machine is rated 75 dB — that means ~6000 rpm-class fans.
- Amperage: your 2.7 A guess is in the right class. Anything **2.0–3.5 A @ 12 V** per fan is correct (250+ CFM). Buy Delta / Sunon / Nidec 12038 6000 rpm or equivalent "12038 high speed" server fans (eBay/AliExpress/Amazon, ~€15–25 each).
- **Never power the miner without both fans spinning** — 1.4+ kW in a tiny chassis cooks the FPGAs in seconds; the control board also monitors fan speed.
- Check the connector on the fan control cable before ordering — you may need to transplant the plugs from any original fan wiring you still have, or re-pin the new fans' 4-pin connectors to match.
- Quiet PC fans (~0.5 A) are NOT enough. Don't.

## 5. First power-on

1. Ethernet into a DHCP router (miner defaults to DHCP).
2. Power on → **be patient**: SD-card checksum 4–5 min → algorithm load 10–12 min → `mining` state. ~15 min total. **Do not configure/burn anything during checksum/loading.**
3. Status meanings (K10Tool "Mnr status"): `loading` → ok, wait · `mining` → normal · `stopping` → something wrong · `programming` → algo burn in progress (40–60 min).
4. If the miner had a static IP from its old life and isn't found: hold the **concave Reset IP button** on the control board a few seconds → back to DHCP. The **protruding Report IP button** makes it report its IP (red LED flashes when done).

## 6. Firmware + WALA flash

**Support is still alive** (replied 2026-11-24, same day). They confirmed: *"The new firmware versions are all compatible with the previous versions. Thus, when testing other algorithms, there is no need to modify the firmware."* — i.e. once you're on `s226d_v2`, algorithm switching is just image + frequency + pool, no firmware juggling.

**Algorithm images now on disk** (all K10-G1):

| Algo / Coin | Local image | Freq (G1) |
|---|---|---|
| alep / ALPH | `K10-G1_release_package-20241028/image/k10_G1-alph-20230809001/…/f8321164.img` | 350 |
| kls / KLS-NTL | `…/k10_G1-kls-20231218001/…/09361165.img` | 320 |
| rxd / RXD | `…/k10_G1-rxd-20230828001/…/d8331164.img` | 300 |
| ton / GRAM | `…/k10-G1-ton-20240619001/…/b8381166.img` | 340 |
| wala / WALA | `K10_G1_WALA/image/…/0b391102.img` | 240 |

No **kaspa** or **pyrin** image was provided (kaspa exists in the tool's algo list; ask support if wanted). On-board `/app/image/` holds 5 chip-ID-bound 2023 images; filename match: `d8331164` = **rxd**; the other four (b904105b, b9061064, e8091005, f8041064) are older builds — the board last ran `alep`.

**Recommended order: bring the machine up on its current firmware first** (board runs `s212a_v2`, algo `alep` images already in `/app/image/` — they survived disassembly). Verify fans/hashboards/temps, *then* upgrade to `s226d_v2` + WALA. One variable at a time.

**Path A — official Windows tool** (`k10tool-020369`, WALA-capable):

1. *Update & Set* → Browse → `K10_G1_WALA/firmware/s226d_v2` folder → Start Update → wait for completion dialog.
2. *Update & Set* → Browse → `K10_G1_WALA/image/waglayla_13_s10sg1_10core_350Mhz_tim_0p4/0b391102.img` → *Algorithm Burn* → OK (40–60 min; auto-loads afterwards).
3. Frequency → **240** (K10-G1 WALA default per `freq_uplimit.csv`).
4. Pool Set tab → algo `wala`, Pool1 `stratum+tcp://jp.mining4people.com:3361`, parameter `fish`, Sub Account = your WALA wallet (worker name auto-derived from miner IP).

**Path B — reversed protocol, no Windows** (spec: [`../PROTOCOL.md`](../PROTOCOL.md), probe: [`probe.py`](probe.py), live-verified 2026-11-24):

1. FTP the whole `s226d_v2` folder → `/app/firmware/s226d_v2/` (user `clouder` / `qweclouder`).
2. **Before activating: fix `global.csv`** — the copy in the package contains someone's TON/GRAM pool + wallet. Point the `pool` lines at the WALA pool (`stratum+tcp://jp.mining4people.com:3361`, algo `wala`) or configure after boot via `setPool`.
3. Write `/app/firmware/current` → `s226d_v2`, then `restart` (TCP 5511).
4. FTP `0b391102.img` → `/app/image/`, then `programImgFile|/app/image/0b391102.img`, poll `getPrgProgress` until 100.
5. `set190InitFreq|240` (or adaptive), `setAutoFanSpeed|true`.

**⚠ Before either path:** the board is currently on `s212a_v2` (< s223), meaning **chip IDs were never read back at factory**. If you ever want ton(GRAM) images, do the chip-ID readback (`Pool Set → Read ID` in the tool) *while the machine still works*, and keep the `chipid.csv` — support needs it to cut GRAM images for this unit. Images are chip-ID-bound (`IsChipIdMatch`), so the 5 images in `/app/image/` only work on this machine — back them up over FTP before touching anything.

**Security:** everything on this box is plaintext + unauthenticated (`systemcmd|<shell>` = remote root on the Pi, FTP with default creds). Keep it on an isolated LAN/VLAN — never port-forwarded.

## 7. Control software on Mac

**K10Tool is no longer needed on the Mac.** The tool was decompiled (ILSpy), the wire protocol fully reversed ([`../PROTOCOL.md`](../PROTOCOL.md)), and live-verified against the board:

- UDP 5510 discovery (`are you crs10 miner?`), TCP 5511 manager JSON API, TCP 5512–5514 per-hashboard stats, FTP 21 for file transfer
- `docs/research/probe.py` — read-only probe client: `python3 docs/research/probe.py all <miner-ip>`
- The native Mac CLI + dashboard is **`k10ctl`** (this repository)

The Windows tool (`k10tool-020369`) remains the fallback for anything exotic. If you ever run it: firewall off, Mac/VM and miner on the same L2 segment (Wi-Fi vs wired on the router are different LANs).

## 8. Vendor materials (not included in this repo)

| Package | What it is |
|---|---|
| `K10_Quick_Start_Guide-v1_0_8.pdf` | Official manual (31 pp) — assembly photos pp. 6–7 |
| `K10_G1_WALA.7z` | Firmware `s226d_v2` + WALA algorithm image (from support) |
| `k10tool-020369.rar` | K10Tool v2.3.69 (Windows, supports WALA) |
| `K10_Tool-020364.7z` | Older K10Tool v2.3.64 |

Official firmware mirror (all variants, 2024-05-29 release): jinglemining.net "SuperScalar K10 General Firmware and Manual" — only needed if you want the older ALPH/KLS/RXD/IRON algorithm images.

## 9. Reality check (as of 2026-11)

- WALA/Waglayla currently has **no listed exchange value** (WhatToMine shows $0, network hashrate collapsed). Your ~25 GH/s would earn ≈ **€0/day** while burning ~35 kWh/day ≈ **€10–12/day** at typical EU residential rates.
- Older algorithms (RXD/ALPH/KAS) on the K10 were also net-negative on Kryptex's calculator.
- So: bring it up as a hobby/experiment, or run it only on essentially-free power (solar surplus etc.). As a money-making miner this box is done — the company itself moved on (superscalar.io's certificate has even expired).

## 10. Still to verify on your bench

Live status 2026-11-24 (details: `FINDINGS.md` §8b): control board runs standalone at `192.168.1.50`, firmware `s212a_v2`, manager 8.8.0, board rev 0501-新V2, chips = Clouder CR600, 5 algo images (2023, chip-ID-bound to this unit) in `/app/image/`. Boot errors without hashboards/fans (serial 1–3 fail, fan 1/2 abnormal, CR600 read fail) are all expected.

- [ ] Order 2 × 12038 12 V PWM fans (~2.4–3.4 A class; controller only drives the PWM signal + tach, power comes from the PSU harness)
- [ ] Multimeter the fan-harness connector pinout before first plug-in (which pins carry +12 V vs PWM/tach)
- [ ] PSU box present in chassis + its 19-connector harness
- [ ] Both SD cards present and seated
- [ ] No damaged/missing socket pins on hashboard power inputs
- [ ] Reassemble per §2 → `python3 docs/research/probe.py all 192.168.1.50` → expect `fpga_num 12`, both fans RPM, ~15 min to `mining`
- [ ] Back up the 5 images in `/app/image/` over FTP before any firmware work
