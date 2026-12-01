"""Menu-scan reliability: lagging display, scan retry, write refresh, watchdog."""
import time

import pytest

import nilan_api
from nilan_cts600 import CTS600, Key


class LaggingPanel(CTS600):
    """CTS600 whose display rows update one state request after a key press.

    Models the behaviour seen in packet captures: the responses to a key press
    may still carry the old rows, or only the new first row.
    """

    MENU = [("STATUS", "WARTEN"), ("RAUM", "T15 21°C"), ("FRISCHL.", "T1  11°C"),
            ("KONDENS.", "T5  11°C"), ("VERDAMP.", "T6  18°C")]

    def __init__(self, lag_steps):
        super().__init__(port="/dev/null")
        self.settle_delay = 0
        self.pos = 0
        self.shown = self.MENU[0]
        self.pending = []
        self.lag_steps = lag_steps
        self.presses = 0

    def display(self, newline="/"):
        return newline.join(self.shown)

    def wi_ro_regs(self, address, *values):
        assert address == 0x100
        code = values[0]
        if code == 0:
            if self.pending:
                step = self.pending.pop(0)
                if step:
                    self.shown = step
            return
        self.presses += 1
        if code == int(Key.DOWN) and self.pos < len(self.MENU) - 1:
            self.pos += 1
            new = self.MENU[self.pos]
            lag = self.lag_steps
            if lag == 0:
                self.shown = new
            elif lag == 1:  # the release still answers with the old rows
                self.pending = [None, new]
            else:  # then the first row arrives before the second
                self.pending = [None, (new[0], self.shown[1]), new]


@pytest.mark.parametrize("lag", [0, 1, 2])
def test_key_press_waits_for_stable_display(lag):
    panel = LaggingPanel(lag)
    seen = [panel.display()]
    for _ in range(len(LaggingPanel.MENU) - 1):
        seen.append(panel.key(Key.DOWN))
    assert seen == ["/".join(r) for r in LaggingPanel.MENU]


def test_key_press_sends_a_single_press_frame_then_release():
    panel = LaggingPanel(0)
    frames = []
    original = panel.wi_ro_regs
    panel.wi_ro_regs = lambda address, *values: (frames.append(values[0]), original(address, *values))
    panel.key(Key.DOWN)
    assert frames[:2] == [int(Key.DOWN), 0]
    assert int(Key.DOWN) not in frames[1:]


def test_key_press_at_menu_end_gives_up_after_settle_polls():
    panel = LaggingPanel(1)
    panel.pos = len(LaggingPanel.MENU) - 1
    panel.shown = LaggingPanel.MENU[-1]
    panel.key(Key.DOWN)
    assert panel.display() == "/".join(LaggingPanel.MENU[-1])


def test_menu_scan_reads_negative_outdoor_temperature(monkeypatch):
    panel = CTS600(port="/dev/null")
    displays = iter([
        "AUS/>2< 22°C", "AUS/>2< 22°C", "ANZEIGE/DATEN", "STATUS/AUS", "RAUM/T15 21°C",
        "ZULUFT/T2 18°C", "FRISCHL./T1 -3°C", "KONDENS./T5 14°C",
        "VERDAMP./T6 7°C", "ZULUFT/STUFE 0", "ABLUFT/STUFE 0", "ANZEIGE/DATEN",
    ])
    current = ""

    def key(_):
        nonlocal current
        current = next(displays)
        return current

    monkeypatch.setattr(panel, "key", key)
    monkeypatch.setattr(panel, "display", lambda: current)
    monkeypatch.setattr(panel, "led", lambda: "off")

    data = panel.scanData()

    assert {key: data[key] for key in ("T2", "T1", "T5", "T6", "ABLUFT_STUFE")} == {
        "T2": 18, "T1": -3, "T5": 14, "T6": 7, "ABLUFT_STUFE": 0
    }


class FlakyScanner:
    def __init__(self, results):
        self.results = list(results)
        self.data = {}
        self.metaData = {}
        self.scans = 0

    def updateData(self, show):
        self.scans += 1
        self.data = dict(self.results.pop(0))

    def display(self):
        return "ANZEIGE/DATEN"


GOOD = {"T15": 21, "T1": 11, "T5": 11, "status": "WARTEN"}


def _real_device(monkeypatch, cts):
    monkeypatch.setattr(nilan_api, "MOCKUP", False)
    device = nilan_api.NilanDevice()
    device._cts = cts
    return device


def test_incomplete_scan_is_repeated_before_poll_fails(monkeypatch):
    cts = FlakyScanner([{"T15": 21}, GOOD])
    device = _real_device(monkeypatch, cts)
    data = device.refresh()
    assert cts.scans == 2
    assert data["T5"] == 11
    assert device.readiness()["ready"] is True


def test_poll_fails_after_all_scan_attempts(monkeypatch):
    monkeypatch.setattr(nilan_api, "SCAN_ATTEMPTS", 2)
    cts = FlakyScanner([{"status": "WARTEN"}, {"status": "WARTEN"}])
    device = _real_device(monkeypatch, cts)
    with pytest.raises(RuntimeError, match=nilan_api.SCAN_ERROR_PREFIX):
        device.refresh()
    assert cts.scans == 2


def test_write_succeeds_even_if_refresh_afterwards_is_incomplete(monkeypatch):
    monkeypatch.setattr(nilan_api, "SCAN_ATTEMPTS", 1)
    device = _real_device(monkeypatch, FlakyScanner([{"status": "WARTEN"}]))
    calls = []
    monkeypatch.setattr(device, "_retry", lambda method, *a: calls.append(method))
    device.set_temp(22)  # must not raise
    assert calls == ["setThermostat"]
    assert device._last_error.startswith(nilan_api.SCAN_ERROR_PREFIX)


def test_language_switch_is_opt_in():
    assert nilan_api.SET_LANGUAGE == ""


def _degraded_watchdog(monkeypatch, tmp_path, last_error, crc_fails=0):
    marker = tmp_path / "recover"
    monkeypatch.setattr(nilan_api, "TUNNEL_RECOVERY_FILE", str(marker))
    monkeypatch.setattr(nilan_api, "TUNNEL_RECOVERY_THRESHOLD_SECONDS", 0)
    dev = nilan_api.NilanDevice()
    dev._worker_last_progress_monotonic = time.monotonic()
    monkeypatch.setattr(dev, "readiness", lambda: {"ready": False, "last_error": last_error,
                                                  "scan_crc_fails": crc_fails})
    wd = nilan_api.LivenessWatchdog(dev)
    wd._started_ts = time.monotonic() - 10_000
    return wd, marker


def _one_tick(monkeypatch, wd):
    waits = iter([False, True])
    monkeypatch.setattr(wd._stop, "wait", lambda _s: next(waits))
    wd._loop()


def test_watchdog_does_not_reconnect_tunnel_for_incomplete_scans(monkeypatch, tmp_path):
    wd, marker = _degraded_watchdog(monkeypatch, tmp_path, nilan_api.SCAN_ERROR_PREFIX + ": T5")
    monkeypatch.setattr(wd, "_degraded_since", time.monotonic() - 120)
    _one_tick(monkeypatch, wd)
    assert not marker.exists()


def test_watchdog_still_reconnects_tunnel_for_io_errors(monkeypatch, tmp_path):
    wd, marker = _degraded_watchdog(monkeypatch, tmp_path, "Modbus Error: [Connection]")
    monkeypatch.setattr(wd, "_degraded_since", time.monotonic() - 120)
    _one_tick(monkeypatch, wd)
    assert marker.exists()


def test_watchdog_reconnects_when_incomplete_scans_had_crc_failures(monkeypatch, tmp_path):
    wd, marker = _degraded_watchdog(monkeypatch, tmp_path, nilan_api.SCAN_ERROR_PREFIX + ": T5", crc_fails=2)
    monkeypatch.setattr(wd, "_degraded_since", time.monotonic() - 120)
    _one_tick(monkeypatch, wd)
    assert marker.exists()


def test_watchdog_reconnects_after_long_run_of_incomplete_scans(monkeypatch, tmp_path):
    wd, marker = _degraded_watchdog(monkeypatch, tmp_path, nilan_api.SCAN_ERROR_PREFIX + ": T5")
    monkeypatch.setattr(wd, "_degraded_since",
                        time.monotonic() - nilan_api.SCAN_ONLY_RECOVERY_SECONDS - 1)
    _one_tick(monkeypatch, wd)
    assert marker.exists()


class CrcFailingScanner(FlakyScanner):
    def updateData(self, show):
        super().updateData(show)
        self.crc_fails = getattr(self, "crc_fails", 0) + 3


def test_scan_records_crc_failures_for_the_watchdog(monkeypatch):
    monkeypatch.setattr(nilan_api, "SCAN_ATTEMPTS", 1)
    device = _real_device(monkeypatch, CrcFailingScanner([{"status": "WARTEN"}]))
    with pytest.raises(RuntimeError):
        device.refresh()
    assert device.readiness()["scan_crc_fails"] == 3


def test_failed_read_back_after_write_marks_state_unverified(monkeypatch):
    monkeypatch.setattr(nilan_api, "SCAN_ATTEMPTS", 1)
    device = _real_device(monkeypatch, FlakyScanner([GOOD, {"status": "WARTEN"}, GOOD]))
    device.refresh()
    assert device.readiness()["ready"] is True
    monkeypatch.setattr(device, "_retry", lambda method, *a: None)
    device.set_temp(22)
    assert device.readiness()["ready"] is False
    assert device.status()["state_verified"] is False
    device.refresh()
    assert device.readiness()["ready"] is True
    assert device.status()["state_verified"] is True
