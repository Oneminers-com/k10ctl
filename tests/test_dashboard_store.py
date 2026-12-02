"""Unit tests for SQLite history store, alert engine, and HTTP dashboard endpoints."""

from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
import urllib.request
from pathlib import Path

from k10ctl.alerts import AlertEngine
from k10ctl.config import AlertConfig, AppConfig
from k10ctl.db import TelemetryStore
from k10ctl.server import DashboardRuntime, JobManager, create_http_server, discover_local_assets
from k10ctl.telemetry import FullStatus, parse_manager_telemetry
from tests.test_protocol import LIVE_MNG_FIXTURE, MockK10TcpServer


class DashboardAndAlertTests(unittest.TestCase):
    def test_sqlite_store_rollups_transitions_and_retention(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = TelemetryStore(Path(tmp) / "history.db", retention_days=30)
            try:
                now = time.time()
                m1 = parse_manager_telemetry({**LIVE_MNG_FIXTURE, "process": "stopping", "boardavgtemper": "30.0"})
                m2 = parse_manager_telemetry({**LIVE_MNG_FIXTURE, "process": "mining", "boardavgtemper": "52.0", "hashrates_miner": "45.0"})
                store.record_status(FullStatus(timestamp="t1", ip="10.0.0.1", reachable=True, manager=m1), ts=now - 120)
                store.record_status(FullStatus(timestamp="t2", ip="10.0.0.1", reachable=True, manager=m2), ts=now - 60)
                # Old sample outside 30-day retention
                store.record_status(FullStatus(timestamp="old", ip="10.0.0.1", reachable=True, manager=m1), ts=now - 40 * 86400)

                pruned = store.prune_old(now=now)
                self.assertGreaterEqual(pruned, 1)

                hist = store.get_rollup_history("10.0.0.1", since_seconds=3600, bucket_seconds=60)
                self.assertEqual(len(hist), 2)
                states = store.get_state_timeline("10.0.0.1", since_seconds=3600)
                self.assertEqual(len(states), 2)
                self.assertEqual(states[-1]["to_state"], "mining")
            finally:
                store.close()

    def test_alert_engine_thermal_state_fan_and_hash_burst(self):
        cfg = AlertConfig(
            board_temp_max=60.0,
            psu_temp_max=90.0,
            non_mining_minutes=20,
            fan_rpm_min=1000,
            hash_error_burst=50,
            macos_notify=False,
        )
        engine = AlertEngine(cfg, cooldown_seconds=60.0)
        t0 = 1_700_000_000.0

        # Non-mining start (t=0): no state alert yet
        m_stop = parse_manager_telemetry({**LIVE_MNG_FIXTURE, "process": "stopping", "error": ""})
        a0 = engine.evaluate(FullStatus("t", "10.0.0.2", True, manager=m_stop), now=t0)
        self.assertEqual(a0, [])

        # 25 min later still stopping -> state alert triggers
        a1 = engine.evaluate(FullStatus("t", "10.0.0.2", True, manager=m_stop), now=t0 + 25 * 60)
        self.assertTrue(any(a.category == "state" for a in a1))

        # Mining with hot board, low fan, and hash-error burst
        m_hot = parse_manager_telemetry(
            {
                **LIVE_MNG_FIXTURE,
                "process": "mining",
                "board0temp1": "68.5",
                "fan": "500,3200",
                "hash_error": 100,
                "error": "",
            }
        )
        # First sample establishes baseline hash_error=0 -> delta=100 triggers burst!
        a2 = engine.evaluate(FullStatus("t", "10.0.0.2", True, manager=m_hot), now=t0 + 30 * 60)
        cats = {a.category for a in a2}
        self.assertIn("thermal", cats)
        self.assertIn("fan", cats)
        self.assertIn("hash_error", cats)

    def test_dashboard_http_endpoints_and_prometheus_metrics(self):
        def _mock(cmd: str) -> str:
            if cmd == "getMngStatus":
                return json.dumps(LIVE_MNG_FIXTURE)
            if cmd in ("ledCrtl", "ledClose"):
                return '{"result": "true"}'
            return '{"result": 1}'

        mock_srv = MockK10TcpServer(_mock)
        with tempfile.TemporaryDirectory() as tmp:
            cfg = AppConfig()
            cfg.api.manager_port = mock_srv.port
            cfg.api.miner_ports = (mock_srv.port + 100,)
            cfg.alerts.macos_notify = False

            runtime = DashboardRuntime(cfg, miners=["127.0.0.1"], poll_interval=60, db_path=Path(tmp) / "h.db")
            runtime.poll_once()
            http_srv = create_http_server(runtime, host="127.0.0.1", port=0)
            port = http_srv.server_address[1]
            t = threading.Thread(target=http_srv.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
            t.start()
            try:
                base = f"http://127.0.0.1:{port}"
                html = urllib.request.urlopen(f"{base}/").read().decode()
                self.assertIn("k10ctl", html)

                health = json.loads(urllib.request.urlopen(f"{base}/api/health").read().decode())
                self.assertTrue(health["ok"])
                self.assertEqual(health["poll_cycles"], 1)

                ov = json.loads(urllib.request.urlopen(f"{base}/api/miners").read().decode())
                self.assertEqual(len(ov["miners"]), 1)
                self.assertEqual(ov["miners"][0]["status"]["manager"]["version"], "s212a_v2")

                metrics = urllib.request.urlopen(f"{base}/metrics").read().decode()
                self.assertIn('k10_up{miner="127.0.0.1"} 1', metrics)
                self.assertIn('k10_state{miner="127.0.0.1",state="stopping"} 1', metrics)

                # LED toggle switch state tracking
                def _post(path: str, body: dict):
                    req = urllib.request.Request(
                        f"{base}{path}",
                        data=json.dumps(body).encode("utf-8"),
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    return json.loads(urllib.request.urlopen(req).read().decode())

                led1 = _post("/api/miners/127.0.0.1/control", {"action": "flash-led"})
                self.assertTrue(led1["ok"])
                self.assertTrue(led1["led_on"])
                led2 = _post("/api/miners/127.0.0.1/control", {"action": "led-off"})
                self.assertTrue(led2["ok"])
                self.assertFalse(led2["led_on"])

                # Pool dry-run with URL + wallet + custom password
                pool_res = _post(
                    "/api/miners/127.0.0.1/pool",
                    {
                        "algo": "wala",
                        "param": "default",
                        "dry_run": True,
                        "pools": [
                            {
                                "url": "stratum+tcp://pool.wala.io:3333",
                                "user": "WALA_ADDR.001",
                                "password": "secret",
                            }
                        ],
                    },
                )
                self.assertTrue(pool_res["dry_run"])
                self.assertEqual(pool_res["pools"][0]["password"], "secret")
                self.assertIn("-p secret", pool_res["pools"][0]["extra_args"])

                # Local asset discovery endpoint
                assets = json.loads(urllib.request.urlopen(f"{base}/api/local/assets").read().decode())
                self.assertIn("firmwares", assets)
                self.assertIn("images", assets)

                # Job manager tracking
                jm = JobManager()
                j = jm.create("firmware_upload", "127.0.0.1", "starting")
                jm.update(j.id, phase="uploading", percent=42.5, log="Uploaded manager")
                snap = jm.get(j.id)
                self.assertEqual(snap["percent"], 42.5)
                self.assertTrue(jm.has_running_for_ip("127.0.0.1"))
                jm.update(j.id, status="done", percent=100.0)
                self.assertFalse(jm.has_running_for_ip("127.0.0.1"))
            finally:
                http_srv.shutdown()
                http_srv.server_close()
                runtime.stop_poller()
                mock_srv.close()


if __name__ == "__main__":
    unittest.main()
