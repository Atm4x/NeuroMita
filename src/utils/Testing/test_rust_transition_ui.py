import os
import sys
import threading
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest


@pytest.fixture
def panel(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("NEUROMITA_BASE_DIR", str(tmp_path))
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    from PyQt6.QtWidgets import QApplication, QMessageBox, QWidget, QVBoxLayout
    from controllers.gui import rust_transition_ui as ui
    from controllers.gui.qt_dispatch import install_qt_dispatcher

    app = QApplication.instance() or QApplication([])
    install_qt_dispatcher()
    window = QWidget()
    layout = QVBoxLayout(window)
    (tmp_path / "Launcher.exe").touch()
    api = SimpleNamespace(available=Mock(return_value=True), install=Mock(return_value="a" * 32))
    monkeypatch.setitem(sys.modules, "rust_transition", api)
    monkeypatch.setattr(ui, "show_error", Mock())
    ask = Mock(return_value=QMessageBox.StandardButton.Yes)
    monkeypatch.setattr(QMessageBox, "question", ask)
    enabled, progress = Mock(), Mock()
    def create(contour="test", pending=False):
        button = ui.create_transition_button(contour, lambda: pending, enabled, progress, Mock())
        if button is not None:
            layout.addWidget(button)
        return button

    yield SimpleNamespace(**locals())
    window.deleteLater()
    app.processEvents()


def test_progress(panel):
    update = Mock()
    for message, pct in [("Rust 30%", 30), ("Unity 20%", 20), ("Settings …", None), ("History …", None)]:
        panel.ui.transition_progress(message, update)
        assert update.call_args.args[0] == pct
        assert update.call_args.args[1]


def test_history_progress_reports_elapsed_and_volume(panel):
    update = Mock()
    panel.ui.transition_progress("History 735 6 19451", update)
    percent, text = update.call_args.args
    assert percent is None and "12:15" in text and "19451" in text and "6" in text
    panel.ui.transition_progress("History check", update)
    assert update.call_args.args[1] != text


def test_visibility_and_consent(panel):
    assert panel.create("release") is None
    panel.api.available.assert_not_called()
    panel.api.available.return_value = False
    assert panel.create() is None
    panel.api.available.return_value = True
    no = panel.QMessageBox.StandardButton.No
    panel.ask.return_value = no
    panel.create().click()
    assert panel.ask.call_args.args[-1] == no
    panel.api.install.assert_not_called()
    panel.enabled.assert_not_called()


def test_pending_update(panel, monkeypatch):
    warning = Mock()
    monkeypatch.setattr(panel.QMessageBox, "warning", warning)
    panel.create(pending=True).click()
    warning.assert_called_once()
    panel.api.install.assert_not_called()


def wait_until(panel, done):
    deadline = time.monotonic() + 5
    while not done():
        assert time.monotonic() < deadline
        panel.app.processEvents()
        time.sleep(0.005)


@pytest.mark.parametrize("failure", [OSError("download"), "", "bad-id"])
def test_error_does_not_close(panel, failure):
    if isinstance(failure, Exception):
        panel.api.install.side_effect = failure
    else:
        panel.api.install.return_value = failure
    panel.create().click()
    wait_until(panel, lambda: panel.ui.show_error.called)
    panel.enabled.assert_called_with(True)
    assert not hasattr(panel.window, "pending_rust_transition")


def test_install_and_deferred_launch(panel, monkeypatch):
    def install(root, progress):
        assert threading.current_thread() is not threading.main_thread()
        assert root == panel.tmp_path
        progress("50%")
        return "a" * 32

    panel.api.install.side_effect = install
    spawn = Mock()
    monkeypatch.setattr(panel.ui.subprocess, "Popen", spawn)
    panel.window.show()
    panel.create().click()
    panel.enabled.assert_called_with(False)
    wait_until(panel, lambda: hasattr(panel.window, "pending_rust_transition"))
    panel.progress.assert_called_with("50%")
    assert not panel.window.isVisible()
    spawn.assert_not_called()
    panel.window.pending_rust_transition.launch()
    assert spawn.call_args.args[0] == [
        str(panel.tmp_path / "Launcher.exe"), "--test-transition", "a" * 32,
        "--wait-pid", str(os.getpid()),
    ]
    assert spawn.call_args.kwargs["cwd"] == str(panel.tmp_path)
