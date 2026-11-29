"""A recorder's POST_RUN/AWAIT_UNCOVER snapshot cannot ask under the splash.

Uses the real window and timers, fake device discovery, isolated settings, and
captured commands. No spectrometer, recorder process, or real run is touched.
"""
import os
from pathlib import Path
import sys
import tempfile
import time

os.environ["QT_QPA_PLATFORM"] = "offscreen"
HOME = tempfile.mkdtemp(prefix="lk_prompt_")
os.environ.update(LIGHTKEEPER_HOME=HOME, LIGHTKEEPER_AUTOCONNECT="0", LIGHTKEEPER_NO_INSTALL="1",
                  LIGHTKEEPER_DATA_ROOT=str(Path(HOME) / "runs"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from PySide6 import QtWidgets as Q
from lightkeeper import splash, ui

app = Q.QApplication(sys.argv[:1])
ui.list_devices = lambda *args: ([], [])
ui.live_sessions = lambda: []
ui.open_runs = lambda: []
splash._load_libraries = lambda _: None


def pump(seconds):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        app.processEvents()
        time.sleep(0.005)


for state, command in (("POST_RUN", "pause_dark"), ("AWAIT_COVER", "collect_dark"), ("AWAIT_UNCOVER", "continue")):
    _, w, sp = splash.start([sys.argv[0]])
    sent = []
    w._cmd = lambda *args: sent.append(args)
    w._apply_snapshot(dict(state=state))
    w._handle(dict(type="state", state=state))
    pump(0.12)
    assert sp.isVisible() and not w._started
    assert w.dark_prompt.isHidden() and not sent
    assert w._on_started.count(w._queue_dark_prompt) == 1
    pump(0.7)
    assert not sp.isVisible() and w._started
    assert w.dark_prompt.isVisible() and not sent
    if state == "POST_RUN":
        w.btn_dark_later.click()
        assert w.dark_prompt.isHidden() and not sent
        w._request_run_dark()
        assert w.dark_prompt.isVisible()
    w.btn_dark_confirm.click()
    assert sent == [(command,)], sent
    print(f"PASS {state}: splash closed before one nonmodal prompt, click sent {command}", flush=True)
    # A state change hides controls immediately, including transitions while the window is unattended.
    w._set_state("DISCONNECTED")
    assert w.dark_prompt.isHidden()
    w.close()
    app.processEvents()

w = ui.Window()
w.show()
app.processEvents()
w.btn_setup.click()
assert w.setup.isHidden() and w.btn_setup.text() == "Show setup"
w.btn_setup.click()
assert w.setup.isVisible() and w.btn_setup.text() == "Hide setup"
assert w.btn_load_setup.text() == "Load setup from a run…"
w.run_days.setValue(3)
assert w._plan().run_days == 3 and w._plan().auto_background
w.info["model"] = "USB650"
w._sky_background_option()
assert w.cb_sky_background.isEnabled()
w.cb_sky_background.setChecked(True)
assert w._plan().early_sky_background
w.info["model"] = "MayaPro2000"
w._sky_background_option()
assert not w._plan().early_sky_background
w.cb_post.setChecked(False)
assert not w._plan().auto_background
w._handle(dict(type="background_notification", text="Background at 00:01."))
assert "00:01" in w.statusBar().currentMessage()
from lightkeeper.procs import app_home, write_json_atomic
notice = dict(serial="SIM-TEST", acquired_local="2026-11-29T00:01:23-05:00", text="Check the canopy background.")
write_json_atomic(app_home() / "logs" / "background_SIM-TEST.json", notice)
w._read_background_notices()
assert w.statusBar().currentMessage() == notice["text"]
w._read_background_notices()
w._handle(dict(notice, type="background_notification"))
assert w.log_box.toPlainText().count(notice["text"]) == 1
w.close()
app.processEvents()
print("PASS recorder startup prompts", flush=True)
