"""Tests of the plausibility guard (LOCAL PATCH in tibber_client.py).

Needs homeassistant, smllib and pytest:
PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 python -m pytest tests/test_guard.py
"""
import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from smllib import SmlStreamReader
from smllib.crc import x25
from smllib.sml import ObisCode, SmlListEntry

sys.path.insert(0, str(Path(__file__).parent.parent))
from custom_components.tibber_local import tibber_client as tc  # noqa: E402
from custom_components.tibber_local.const import GUARD_REASONS  # noqa: E402

POWER = "0100100700ff"
TOTAL = "0100010800ff"
METER_ID = "0100600100ff"
METER_ID_HEX = "0a01414243000012abcd"
WH = 1_234_567.0


class Feed:
    """A bridge plus a fake clock"""

    def __init__(self, monkeypatch):
        self.now = 1_000_000.0
        monkeypatch.setattr(tc, "time_module", SimpleNamespace(time=lambda: self.now))
        self.bridge = tc.TibberLocalBridge(host="1.2.3.4", api_token=None, pwd="x", websession=object(), node_num=1)
        self.wh = WH

    def send(self, power=10411, scaler=-2, wh=None, dt=3, extra=(), **kwargs):
        self.now += dt
        self.wh = self.wh + 0.1 if wh is None else self.wh
        entries = [entry(POWER, power, scaler), entry(TOTAL, round((self.wh if wh is None else wh) * 10), -1), *extra]
        return asyncio.run(self.bridge._finalize_sml_list(entries, **kwargs))

    def good(self, count=1, **kwargs):
        assert all([self.send(**kwargs) for _ in range(count)])

    @property
    def power(self):
        return self.bridge._obis_values[POWER].get_value()


def entry(obis, value, scaler):
    e = SmlListEntry()
    e.obis, e.value, e.scaler, e.unit = ObisCode(obis), value, scaler, None
    return e


@pytest.fixture
def feed(monkeypatch):
    return Feed(monkeypatch)


# --- scaler check ---------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("bad", [0, None, -1])
def test_wrong_scaler_is_rejected(feed, caplog, bad):
    feed.good(10)
    wh, known = feed.bridge._guard_last_import_wh, {k: set(v) for k, v in feed.bridge._guard_scalers.items()}
    assert feed.send(scaler=bad) is False
    assert feed.power == 104.11
    assert feed.bridge._guard_last_reason == "scaler"
    assert feed.bridge._guard_total_rejects == 1
    assert feed.bridge.guard_status() == (False, "recent_reject")
    assert feed.bridge._guard_last_import_wh == wh and feed.bridge._guard_scalers == known
    assert f"{POWER} value: 10411 scaler: -2 -> {bad}" in caplog.text
    feed.good(power=9931)
    assert feed.power == 99.31
    feed.good(11)
    assert feed.bridge.guard_status() == (True, "ok")


@pytest.mark.parametrize("bad", [0, None])
@pytest.mark.parametrize("good_before", [0, 1, 4])
def test_bad_package_while_learning(feed, bad, good_before):
    feed.good(good_before)
    assert feed.send(scaler=bad) is True  # nothing to compare with yet
    feed.good(20)
    assert feed.bridge._guard_total_rejects == 0
    assert feed.send(scaler=bad) is False


def test_lasting_change_recovers(feed):
    feed.good(10)
    start = feed.now
    while not feed.send(power=104, scaler=0):
        assert feed.now - start < 600
    assert 470 < feed.now - start < 500
    feed.good(100, power=104, scaler=0)
    assert feed.power == 104


def test_lasting_change_together_with_new_meter_total(feed):
    feed.good(10)
    start, wh = feed.now, 1000.0
    while not feed.send(power=104, scaler=0, wh=wh):
        wh += 0.1
        assert feed.now - start < 1000
    assert 900 <= feed.now - start < 910
    assert feed.send(power=104, scaler=0, wh=wh + 0.1) is True


@pytest.mark.parametrize("pattern", ["AB", "AAAAAAAAAB", "A" * 100 + "B" * 20])
def test_alternating_scalers(feed, pattern):
    feed.good(10)
    start, last_reject = feed.now, None
    for _ in range(4 * 3600 // (3 * len(pattern))):
        for kind in pattern:
            if not feed.send(power=104 if kind == "B" else 10411, scaler=0 if kind == "B" else -2):
                assert kind == "B"
                last_reject = feed.now
    assert last_reject - start < 2400


def test_sporadic_bursts_never_become_known(feed):
    feed.good(10)
    for _ in range(50):  # a burst of 20 corrupted packages (~1 min) every 1.5 h
        assert not any(feed.send(scaler=0) for _ in range(20))
        feed.good(1, dt=5400)
    assert feed.bridge._guard_scalers[POWER] == {-2}


def test_two_bursts_within_an_hour_do_not_become_known(feed):
    feed.good(10)
    for _ in range(2):
        assert not any(feed.send(scaler=0) for _ in range(20))
        feed.good(400)
    assert feed.send(scaler=0) is False


def test_new_missing_and_text_entries(feed):
    feed.good(10, extra=[entry(METER_ID, METER_ID_HEX, None), entry("0100200700ff", 2301, -1)])
    feed.good(extra=[entry(METER_ID, METER_ID_HEX, 0)])  # text: scaler is irrelevant
    feed.good()  # codes missing
    feed.good(extra=[entry("0100240700ff", 500, 0)])  # new code
    assert feed.bridge._guard_total_rejects == 0
    assert METER_ID not in feed.bridge._guard_scalers


def test_unguarded(feed):
    """guard=False (used by mode 10): everything is taken over and nothing is learned"""
    for i in range(10):
        assert feed.send(scaler=-2 if i % 2 else 0, wh=4, guard=False) is True
    assert feed.bridge._guard_total_rejects == 0
    assert feed.bridge._guard_scalers == {} and feed.bridge._guard_scaler_learning == {}


def test_plaintext(feed):
    retries = feed.bridge.MAX_READ_RETRIES
    for i in range(30):
        feed.now += 3
        value = f"{104 + i}" if i % 2 else f"{104 + i}.11"  # int and float alternate
        asyncio.run(feed.bridge.mode_99_read_plaintext(f"1-0:1.8.0*255(001234.{5000 + i}*kWh)\r\n1-0:16.7.0*255({value}*W)\r\n!", retries, False))
    assert feed.bridge._guard_total_rejects == 0
    assert feed.bridge._obis_values[POWER].value == 133


# --- through the real SML parser, including the log ------------------------------------------------------------------
def sml(power, scaler, wh):
    def val(obis, unit, a_scaler, raw):
        return b"\x77\x07" + bytes.fromhex(obis) + b"\x01\x01" + unit + a_scaler + raw + b"\x01"
    body = val(METER_ID, b"\x01", b"\x01", b"\x0b" + bytes.fromhex(METER_ID_HEX))
    body += val(TOTAL, b"\x62\x1e", b"\x52\xff", b"\x59" + round(wh * 10).to_bytes(8, "big"))
    body += val(POWER, b"\x62\x1b", b"\x01" if scaler is None else b"\x52" + scaler.to_bytes(1, "big", signed=True),
                b"\x55" + power.to_bytes(4, "big", signed=True))
    pad = -len(body) % 4
    frame = b"\x1b\x1b\x1b\x1b\x01\x01\x01\x01" + body + b"\x00" * pad + b"\x1b\x1b\x1b\x1b\x1a" + bytes([pad])
    return frame + x25.get_crc(frame).to_bytes(2, "big")


@pytest.mark.parametrize("bad", [0, None])
def test_real_sml_frame(feed, caplog, bad):
    def send(*args):
        feed.now += 3
        asyncio.run(feed.bridge.mode_03_read_sml(sml(*args), feed.bridge.MAX_READ_RETRIES, False))
    stream = SmlStreamReader()
    stream.add(sml(10411, bad, WH))
    assert [e.scaler for e in stream.get_frame().get_obis()] == [None, -1, bad]

    for i in range(10):
        send(13486, -2, WH + i)
    assert "RAW PAYLOAD" not in caplog.text
    send(10411, bad, WH + 10)
    assert feed.power == 134.86 and feed.bridge._guard_last_reason == "scaler"
    raw = [r for r in caplog.records if "RAW PAYLOAD" in r.message]
    assert len(raw) == 1 and raw[0].message.endswith(sml(10411, bad, WH + 10).hex()) and "METER ID" in raw[0].message
    assert all(METER_ID_HEX not in r.message for r in caplog.records if r not in raw)
    send(10411, bad, WH + 11)  # within a minute: no second payload
    assert sum("RAW PAYLOAD" in r.message for r in caplog.records) == 1
    send(9931, -2, WH + 12)
    assert feed.power == 99.31


# --- import total check (1.8.0) --------------------------------------------------------------------------------------
@pytest.mark.parametrize("wh,reason", [(WH / 1000, "decrease"), (WH - 100, "decrease"), (WH * 10, "jump")])
def test_total_implausible(feed, wh, reason):
    feed.good(10)
    before = feed.bridge._guard_last_import_wh
    assert feed.send(wh=wh, power=1) is False
    assert feed.bridge._guard_last_reason == reason
    assert feed.bridge._guard_last_import_wh == before and feed.power == 104.11
    feed.good()


def test_total_missing_and_zero_at_start(feed):
    assert feed.send(wh=0) is False and feed.bridge._guard_last_reason == "zero_at_start"
    feed.good(10)
    assert asyncio.run(feed.bridge._finalize_sml_list([entry(POWER, 1, -2)])) is False
    assert feed.bridge._guard_last_reason == "missing"


def test_total_rebase_after_900s(feed):
    feed.good(10)
    start, wh = feed.now, 1000.0
    while not feed.send(wh=wh):
        wh += 0.1
        assert feed.now - start < 1000
    assert 900 <= feed.now - start < 910


def test_total_with_wrong_scaler_names_it(feed, caplog):
    feed.good(10)
    feed.now += 3
    bad = [entry(POWER, 10411, -2), entry(TOTAL, round(WH * 10), None)]
    assert asyncio.run(feed.bridge._finalize_sml_list(bad)) is False
    assert feed.bridge._guard_last_reason == "jump"
    assert "scaler: -1 -> None" in caplog.text


@pytest.mark.parametrize("lang", ["de", "en"])
def test_reasons_translated(lang):
    path = Path(tc.__file__).parent / "translations" / f"{lang}.json"
    states = json.loads(path.read_text(encoding="utf-8"))["entity"]["sensor"]["guard_last_reason"]["state"]
    assert set(states) == set(GUARD_REASONS)
