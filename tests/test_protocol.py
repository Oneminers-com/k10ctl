"""Unit tests for wire protocol framing, AES layer, defensive telemetry, and mock TCP server."""

from __future__ import annotations

import json
import socket
import threading
import unittest
from pathlib import Path

from k10ctl.aes import aes_decrypt, aes_encrypt
from k10ctl.protocol import (
    CommandRejectedError,
    K10Client,
    SafetyError,
    trim_balanced_json,
)
from k10ctl.telemetry import (
    MinerState,
    collect_full_status,
    parse_manager_telemetry,
    parse_miner_telemetry,
)

# Recorded live telemetry from 192.168.1.50 (2026-11-24, no hashboards)
LIVE_MNG_FIXTURE = {
    "version": "s212a_v2",
    "fpga_num": 0,
    "fpga_close_num": 0,
    "img_version": "",
    "golden_version": "",
    "file_version": -133951388,
    "fan": "0,0",
    "boardavgtemper": "0.0",
    "board0temp1": "0.0",
    "board0temp2": "0.0",
    "board1temp1": "0.0",
    "board1temp2": "0.0",
    "board2temp1": "0.0",
    "board2temp2": "0.0",
    "power_voltage": "0.000,0.000,0.000,0.000",
    "power_voltage1": "0.000,0.000,0.000,0.000",
    "power_voltage2": "0.000,0.000,0.000,0.000",
    "temper": [0.0] * 12,
    "power_current": "0.000,0.000,0.000,0.000",
    "power_current2": "0.000,0.000,0.000,0.000",
    "power_current3": "0.000,0.000,0.000,0.000",
    "power_temp": "0.000,0.000,0.000,0.000",
    "power_temp1": "0.000,0.000,0.000,0.000",
    "power_temp2": "0.000,0.000,0.000,0.000",
    "hashrates_miner": "0.000000",
    "hashrates_miner_native": "0",
    "system_uptime": 1499,
    "miner_restart_times": 0,
    "algo": "alep",
    "error": "风扇1异常,风扇2异常",
    "s10_type": 2,
    "cr600_ver": 0,
    "hash_error_percent": "",
    "rejected_pi": "",
    "hash_error": 0,
    "remark": "0501-新V2;;;;;;;;;",
    "miner_exit_reason": "",
    "process": "stopping",
    "golden_error": "",
    "baudrate": 115200,
    "current_pool": 0,
    "current_pool_str": "",
    "disk_info": "",
    "miner_uart_err": 0,
    "miner_timeout_err": 0,
    "manager_ver": "8.8.0",
    "frequencies": 0,
    "future_unknown_key": {"nested": [1, 2, 3]},
}


class MockK10TcpServer:
    """Minimal one-shot TCP mock mirroring CRS10 manager behavior."""

    def __init__(self, handler_fn):
        self.handler_fn = handler_fn
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        self.sock.listen(8)
        self.sock.settimeout(0.2)
        self.received: list[str] = []
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self):
        while not self._stop.is_set():
            try:
                conn, _ = self.sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            with conn:
                conn.settimeout(1.0)
                data = conn.recv(65536).decode("utf-8", errors="replace")
                self.received.append(data)
                reply = self.handler_fn(data)
                if reply is not None:
                    conn.sendall(reply.encode("utf-8"))

    def close(self):
        self._stop.set()
        self.sock.close()
        self._thread.join(timeout=2.0)


class ProtocolTests(unittest.TestCase):
    def test_trim_balanced_json_strips_trailing_garbage(self):
        raw = '{"result":"true"}\x00\x00trailing {"extra":1}'
        self.assertEqual(trim_balanced_json(raw), '{"result":"true"}')

    def test_trim_balanced_json_handles_braces_in_strings(self):
        raw = '{"remark":"hello } world","ok":true}GARBAGE'
        self.assertEqual(trim_balanced_json(raw), '{"remark":"hello } world","ok":true}')

    def test_aes_round_trip(self):
        ct = aes_encrypt("getMngStatus", "secret123")
        self.assertEqual(len(ct) % 16, 0)
        pt = aes_decrypt(ct, "secret123")
        self.assertEqual(pt, "getMngStatus")

    def test_defensive_manager_telemetry_parsing(self):
        mgr = parse_manager_telemetry(LIVE_MNG_FIXTURE, chip_freqs=[350] * 12)
        self.assertEqual(mgr.version, "s212a_v2")
        self.assertEqual(mgr.state, MinerState.STOPPING)
        self.assertEqual(mgr.fans, [0, 0])
        self.assertEqual(len(mgr.boards), 3)
        self.assertEqual(len(mgr.boards[0].chip_temps), 4)
        self.assertEqual(mgr.boards[0].chip_freqs, [350, 350, 350, 350])
        self.assertIn("future_unknown_key", mgr.extra)

    def test_defensive_variable_chip_lengths_and_string_temper(self):
        # Simulate assembled miner with unusual chip count (9 chips) and string-encoded temper
        raw = {
            "version": "s226d_v2",
            "process": "mining",
            "fan": "4200,4300",
            "temper": "52.5,53.0,54.1,51.0,55.2,54.8,50.1,51.2,52.3",
            "board0temp1": 48.0,
            "board0temp2": 49.5,
            "power_voltage": "0.80,0.80,0.80,0.80",
            "power_current": "40.0,41.0,39.5,40.5",
            "hashrates_miner": 45.2,
            "algo": "alep",
        }
        mgr = parse_manager_telemetry(raw)
        self.assertEqual(mgr.state, MinerState.MINING)
        self.assertEqual(mgr.fans, [4200, 4300])
        self.assertEqual(len(mgr.chip_temps), 9)
        self.assertAlmostEqual(mgr.max_chip_temp or 0, 55.2)
        self.assertAlmostEqual(mgr.avg_voltage or 0, 0.80)
        self.assertAlmostEqual(mgr.total_current, 161.0)
        self.assertAlmostEqual(mgr.estimated_power_watts, 128.8)

    def test_miner_board_telemetry_parsing(self):
        raw = {
            "algo": "alep",
            "hashrate_avg": 15.1,
            "hashrate_cur": 15.4,
            "realrate": 14.9,
            "solved": 12,
            "accepted": 120,
            "rejected": 1,
            "diff": 4096.0,
            "uptime": 3600,
            "temper": [51.0, 52.0, 50.5, 53.0],
            "hash_error": 2,
            "hash_error_percent": "0.01%",
            "new_field": "kept",
        }
        mt = parse_miner_telemetry(0, 5512, raw)
        self.assertTrue(mt.reachable)
        self.assertEqual(mt.accepted, 120)
        self.assertEqual(mt.chip_temps, [51.0, 52.0, 50.5, 53.0])
        self.assertEqual(mt.extra["new_field"], "kept")

    def test_mock_tcp_client_echo_verification_and_syscmd_guard(self):
        def handle(cmd: str) -> str:
            if cmd == "getMngStatus":
                return json.dumps(LIVE_MNG_FIXTURE) + "\x00\x00JUNK"
            if cmd == "get190AutoAdjustMode":
                return '{"result": 1}'
            if cmd == "get190AutoAdjInitFreq":
                return '{"result": "350,350,350,350"}'
            if cmd == "getPrgProgress":
                return '{"progress": -1}'
            if cmd.startswith("setFanSpeed|"):
                val = cmd.split("|", 1)[1]
                return json.dumps({"result": val})
            if cmd.startswith("setVoltage|"):
                return json.dumps({"result": "0.75"})  # mismatch when 0.80 requested
            if cmd.startswith("systemcmd|ls"):
                return json.dumps({"result": "firmware\nimage\n"})
            return '{"result": "true"}'

        srv = MockK10TcpServer(handle)
        try:
            client = K10Client(
                "127.0.0.1",
                manager_port=srv.port,
                miner_ports=(srv.port + 100,),
                timeout=1.0,
                send_recv_gap=0.001,
            )
            st = collect_full_status(client, include_miners=True, include_freqs=True)
            self.assertTrue(st.reachable)
            self.assertEqual(st.manager.version, "s212a_v2")
            self.assertFalse(st.miners[0].reachable)  # refused port tolerated

            self.assertEqual(client.set_fan_speed(3500), "3500")
            with self.assertRaises(CommandRejectedError):
                client.set_voltage(0.80)

            # Read-only whitelisted systemcmd succeeds; dangerous commands blocked
            self.assertIn("firmware", client.readonly_syscmd("ls -la /app"))
            with self.assertRaises(SafetyError):
                client.readonly_syscmd("rm -rf /app/firmware")
            with self.assertRaises(SafetyError):
                client.readonly_syscmd("cat /etc/passwd")
            with self.assertRaises(SafetyError):
                client.readonly_syscmd("ls /app; id")
        finally:
            srv.close()


if __name__ == "__main__":
    unittest.main()
