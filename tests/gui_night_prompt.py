"""Offscreen recorder popup and reattached window. No hardware, timers shortened only by the test clock."""
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import Mock, patch

from PySide6 import QtCore, QtWidgets as Q

os.environ["QT_QPA_PLATFORM"] = "offscreen"
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from lightkeeper import night_prompt, recorder, ui


def click(box, text):
    next(button for button in box.buttons() if button.text() == text).click()


def check_popup(app, work):
    rec = recorder.Recorder.__new__(recorder.Recorder)
    QtCore.QObject.__init__(rec)
    rec.state = "POST_RUN"
    rec._prompt_box = rec._prompt_key = rec.night_prompt = None
    rec._night_manual = False
    rec.run_dir = work
    rec.hub = SimpleNamespace(n_clients=0)
    rec._refresh_tray = Mock()
    rec._command = Mock()
    offer = dict(type="night_prompt", dir=str(work), deadline=1600.)
    rec._set_state("NIGHT_PROMPT")
    with patch.object(night_prompt, "time") as clock:
        clock.time.return_value = 1000.
        rec._apply(offer, "night_prompt")
        app.processEvents()
        box = rec._prompt_box
        assert box.isVisible() and not box.isModal()
        assert "600 seconds" in box.text() and "outdoor light pollution" in box.text()
        clock.time.return_value += 1
        rec._sync_prompt()
        assert box is rec._prompt_box and "599 seconds" in box.text()
        clock.time.return_value = 1600.
        click(box, night_prompt.YES)
        rec._sync_prompt()
        assert rec._prompt_box is None
        rec._command.assert_not_called()  # recorder engine owns timeout
        for yes in (False, True):
            clock.time.return_value = 1200.
            rec._sync_prompt()
            click(rec._prompt_box, night_prompt.YES if yes else night_prompt.NO)
            rec._command.assert_called_with("night_decision", (str(work), 1600., yes))
            rec._set_state("AWAIT_COVER" if yes else "POST_RUN")
            app.processEvents()
            if not yes:
                rec._set_state("NIGHT_PROMPT")
                rec._apply(offer, "night_prompt")
        assert "Remove the fiber" in rec._prompt_box.text()
        click(rec._prompt_box, night_prompt.COVERED)
        rec._command.assert_called_with("collect_dark", ())
        rec._set_state("DARK")
        app.processEvents()
        assert rec._prompt_box is None
        rec._set_state("AWAIT_UNCOVER")
        app.processEvents()
        click(rec._prompt_box, night_prompt.RESTORED)
        rec._command.assert_called_with("continue", ())
        rec._set_state("STANDBY")
        app.processEvents()

    rec.serial = "SIM0001"
    rec._note = Mock()
    notice = dict(type="background_notification", dir=str(work), session=2,
                  acquired_local="2026-11-29T00:10:01-05:00", text="Raw night spectra saved.")
    assert rec._apply(dict(notice), "background_notification")
    assert rec._apply(dict(notice), "background_notification")  # Recovered after durable notice.
    rec._note.assert_called_once()


def check_window(app, work):
    with (patch.object(ui, "list_devices", return_value=([], [])), patch.object(ui, "live_sessions", return_value=[]),
          patch.object(ui, "open_runs", return_value=[]), patch.object(night_prompt, "time") as clock):
        clock.time.return_value = 1500.
        window = ui.Window()
        window._cmd = Mock()
        window.show()
        offer = dict(type="night_prompt", dir=str(work), deadline=1600.)
        window._apply_snapshot(dict(state="NIGHT_PROMPT", night_prompt=offer))
        app.processEvents()
        assert window.dark_prompt.isVisible() and "100 seconds" in window.dark_prompt_text.text()
        window.btn_dark_skip.click()
        window._cmd.assert_called_once_with("night_decision", str(work), 1600., False)
        window._set_state("STANDBY")
        assert window._night_offer is None and window.dark_prompt.isHidden()
        window._set_state("AWAIT_UNCOVER", "Covered dark saved. Restore the fiber and confirm the input is open.")
        app.processEvents()
        assert window.dark_prompt.isVisible() and "Covered dark saved." in window.dark_prompt_text.text()
        window._set_state("STANDBY", "Armed")
        window.run_dir = str(work / "day_02")
        window.dark_source = "previous day's covered dark"
        window.cb_weather.setChecked(False)
        window._handle(dict(type="day_closed", dir=str(work / "day_01"), next_dir=window.run_dir, post_dark_saved=True))
        assert "available as the next day's dark reference" in window.statusBar().currentMessage()
        window.close()
        app.processEvents()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp:
        os.environ.update(LIGHTKEEPER_HOME=tmp, LIGHTKEEPER_AUTOCONNECT="0", LIGHTKEEPER_NO_INSTALL="1",
                          LIGHTKEEPER_DATA_ROOT=str(Path(tmp) / "runs"))
        app = Q.QApplication.instance() or Q.QApplication([])
        check_popup(app, Path(tmp))
        check_window(app, Path(tmp))
        print("PASS countdown, stale clicks, both decisions, physical confirmations, and snapshot reattach")
