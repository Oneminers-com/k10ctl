# Troubleshooting & Recovery Runbook

## Expected Behavior Without Hashboards (Bench Control Board Only)

When only the control board is powered (no hashboards or fans connected):
- `getMngStatus` on `:5511` succeeds with `process: "stopping"`, `fpga_num: 0`, `fan: "0,0"`.
- Ports `5512–5514` (`getMinerStatus`) refuse connections — this is normal because `manager` does not launch `miner` until hashboards are initialized.
- Telemetry errors such as `串口1第1级上电失败`, `CR600版本过低`, `风扇1异常`, `风扇2异常`, `读0x24错误` are expected without hashboards and fans attached.

## Discovery Fails Over VPN / Routed Subnet

UDP `255.255.255.255:5510` broadcasts do not cross VPN or L3 routers.
- Run `k10ctl scan --subnet 192.168.1.0/24` (sends directed broadcast `192.168.1.255` and runs concurrent TCP 5511 sweep).
- Ensure `[scan].subnets` in `~/.k10ctl/config.toml` includes your miner subnet.

## Write Refused (`UnsafeStateError`)

`k10ctl` refuses writes while `process` is `loading`, `checksum` (`正在校验SD卡数据`), or `programming`.
- Cold boot takes ~15 minutes (4–5 min SD checksum + 10–12 min loading).
- Pass `--wait` to automatically poll until the miner enters `mining` or `stopping`.

## Pool Config Rejected

Per the official K10 guide, if pool configuration fails:
1. Run `k10ctl control allow-load <ip>` (`loadImage`).
2. Retry `k10ctl pool set ...`.

## Firmware Rollback / Unbrick

1. **Software rollback (FTP reachable)**:
   ```bash
   k10ctl firmware list <ip>
   k10ctl firmware rollback <ip> --to s212a_v2 --apply
   ```
2. **Manual FTP recovery (if manager crashed after bad firmware)**:
   Connect via FTP (`port 21`), verify a known-good folder exists under `/app/firmware/<ver>/`, overwrite `/app/firmware/current` with `/app/firmware/<ver>\n`, and power-cycle the board.
3. **IP Reset to DHCP**:
   Press and hold the concave **Reset IP** button on the control board, then re-discover with `k10ctl scan`.
4. **Interrupted Algorithm Burn**:
   If a 40–60 minute burn was interrupted (power loss), the SD card image may fail CRC (`checkAlgoCrcValue`). Re-run `k10ctl algo burn <ip> --img <known-good.img> --apply` once the board is in `stopping` state.
