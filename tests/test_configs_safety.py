"""Unit tests for config CSV parsing, safety guards, and firmware packaging."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from k10ctl.config import AlgoLimit, load_config, write_config_file
from k10ctl.configs import (
    GlobalCsv,
    PoolEntry,
    SetConfigCsv,
    ValidationError,
    parse_freq_uplimit_csv,
    validate_pool_entry,
)
from k10ctl.firmware import FirmwareError, load_firmware_package
from k10ctl.protocol import K10Client, SafetyError
from k10ctl.safety import (
    UnsafeStateError,
    check_write_state,
    validate_frequency,
    validate_voltage,
)
from tests.test_protocol import MockK10TcpServer


SAMPLE_GLOBAL_CSV = """pool,string,-o stratum+tcp://de.alephium.herominers.com:1199 -u WALLET.001 -p x --dev-debug,0
pool,string,-o stratum+tcp://us.alephium.herominers.com:1199 -u WALLET.001 -p x --dev-debug,0
pool_idx,int,0,0
algo,string,alep,0
retries,int,3,0
timeout,int,30,0
max_reject,int,40,0
max_temp,int,60,0
debug,bool,TRUE,0
log,bool,TRUE,0
load_image,bool,FALSE,0
"""

SAMPLE_SETCONFIG = """Set_Fanspeed: 3000
Set_Voltage: 0.80
SetBoardTmp: 60
Set_PwrTmp: 90
Set_i_limit: 180
Set_temper_target: 35
Set_ChipIdFlag: 0
ignoreI2c1:0
"""


class ConfigAndSafetyTests(unittest.TestCase):
    def test_global_csv_round_trip(self):
        g = GlobalCsv.parse(SAMPLE_GLOBAL_CSV)
        self.assertEqual(g.get("algo"), "alep")
        self.assertEqual(len(g.pools), 2)
        self.assertEqual(g.pools[0].url, "stratum+tcp://de.alephium.herominers.com:1199")
        self.assertEqual(g.pools[0].wallet, "WALLET")
        self.assertEqual(g.pools[0].worker, "001")

        g.set_scalar("algo", "wala")
        g.set_pools([PoolEntry("stratum+tcp://pool.wala.io:3333", "WALA_ADDR.rig1", "-p x")])
        re_parsed = GlobalCsv.parse(g.serialize())
        self.assertEqual(re_parsed.get("algo"), "wala")
        self.assertEqual(len(re_parsed.pools), 1)
        self.assertEqual(re_parsed.pools[0].worker, "rig1")

    def test_setconfig_csv_round_trip(self):
        sc = SetConfigCsv.parse(SAMPLE_SETCONFIG)
        self.assertEqual(sc.to_dict()["Set_Fanspeed"], 3000)
        self.assertAlmostEqual(sc.to_dict()["Set_Voltage"], 0.80)
        sc.set("Set_Fanspeed", "4500")
        sc2 = SetConfigCsv.parse(sc.serialize())
        self.assertEqual(sc2.to_dict()["Set_Fanspeed"], 4500)
        self.assertEqual(sc2.to_dict()["ignoreI2c1"], 0)

    def test_freq_uplimit_both_3_and_4_columns(self):
        text = "alep,460,350\nwala,260,240,0.80\n"
        lims = parse_freq_uplimit_csv(text)
        self.assertEqual(lims["alep"].max_freq, 460)
        self.assertIsNone(lims["alep"].default_voltage)
        self.assertEqual(lims["wala"].max_freq, 260)
        self.assertAlmostEqual(lims["wala"].default_voltage, 0.80)

    def test_pool_validation(self):
        warns = validate_pool_entry("stratum+tcp://pool.example.com:4002", "WALLET.001")
        self.assertEqual(warns, [])
        warns2 = validate_pool_entry("stratum+tcp://pool.example.com:4002", "WALLET_ONLY")
        self.assertEqual(len(warns2), 1)
        with self.assertRaises(ValidationError):
            validate_pool_entry("not-a-valid-host", "WALLET.001")

    def test_frequency_cap_and_override(self):
        limits = {"wala": AlgoLimit(algo="wala", max_freq=260, default_freq=240, default_voltage=0.80)}
        validate_frequency(260, "wala", limits)
        with self.assertRaises(SafetyError):
            validate_frequency(270, "wala", limits, force_override=False)
        freq, _ = validate_frequency(270, "wala", limits, force_override=True)
        self.assertEqual(freq, 270)

    def test_voltage_bounds(self):
        self.assertAlmostEqual(validate_voltage(0.80), 0.80)
        with self.assertRaises(ValidationError):
            validate_voltage(0.60)
        with self.assertRaises(ValidationError):
            validate_voltage(1.30)

    def test_state_guard_blocks_loading_and_checksum(self):
        for bad_proc in ("loading", "正在校验SD卡数据", "programming"):
            srv = MockK10TcpServer(lambda _c, p=bad_proc: json.dumps({"process": p, "version": "s226d_v2"}))
            try:
                client = K10Client("127.0.0.1", manager_port=srv.port, send_recv_gap=0.001)
                with self.assertRaises(UnsafeStateError):
                    check_write_state(client, wait=False)
            finally:
                srv.close()

    def test_config_toml_write_and_load_without_hardcoded_creds(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_file = Path(tmp) / "config.toml"
            # Missing file -> credentials empty -> require_credentials fails
            empty = load_config(cfg_file)
            self.assertEqual(empty.ftp.user, "")
            self.assertEqual(empty.ftp.password, "")

            write_config_file(cfg_file, ftp_user="testu", ftp_password="testp", miners=["192.168.1.50"])
            loaded = load_config(cfg_file)
            self.assertEqual(loaded.ftp.require_credentials(), ("testu", "testp"))
            self.assertIn("wala", loaded.algos)
            self.assertEqual(loaded.dashboard.miners, ["192.168.1.50"])

    def test_firmware_package_loader_validates_binaries(self):
        with tempfile.TemporaryDirectory() as tmp:
            fw = Path(tmp) / "s226d_v2"
            fw.mkdir()
            (fw / "manager").write_bytes(b"\x7fELF" + b"\x00" * 100)
            (fw / "miner").write_bytes(b"\x7fELF" + b"\x00" * 200)
            (fw / "global.csv").write_text(SAMPLE_GLOBAL_CSV)
            pkg = load_firmware_package(fw)
            self.assertEqual(pkg.version, "s226d_v2")
            self.assertEqual(pkg.manager_size, 104)
            self.assertEqual(pkg.miner_size, 204)

            bad = Path(tmp) / "broken"
            bad.mkdir()
            with self.assertRaises(FirmwareError):
                load_firmware_package(bad)


if __name__ == "__main__":
    unittest.main()
