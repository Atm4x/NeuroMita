import os
import sys
import threading
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest


@pytest.fixture(scope="module")
def qt_app():
    with pytest.MonkeyPatch.context() as env:
        env.setenv("QT_QPA_PLATFORM", "offscreen")
        from PyQt6.QtWidgets import QApplication
        yield QApplication.instance() or QApplication([])


@pytest.fixture
def panel(tmp_path, monkeypatch, qt_app):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("NEUROMITA_BASE_DIR", str(tmp_path))
    from PyQt6.QtWidgets import QMessageBox, QWidget, QVBoxLayout
    from controllers.gui import rust_transition_ui as ui
    from controllers.gui.qt_dispatch import install_qt_dispatcher

    app = qt_app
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
        settings = {"TESTER_CODE": "fixture", "RUST_TRANSITION_OFFER_SEEN": True}
        button = ui.create_transition_button(
            contour, lambda: pending, enabled, progress, Mock(), settings=settings,
        )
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


@pytest.fixture
def home(panel):
    from controllers.gui.main_window_coordinator import MainWindowCoordinator
    from styles.compose import get_main_window_stylesheet
    from ui.pages.home_page import HomePage
    from ui.pages.home_presentation import HomeState

    values = {"UPDATE_CONTOUR": "test"}
    prefs = SimpleNamespace(get=values.get, set=values.__setitem__, save=Mock())
    state = HomeState(backend_status="Установлен v2026.12.29", unity_status="Не установлен")
    model = Mock(state=state)
    presentation = SimpleNamespace(
        settings=prefs, app=SimpleNamespace(pending_restart_version=""),
        view_models=SimpleNamespace(home=lambda view: model),
    )
    panel.window._page_actions = Mock()
    panel.window.setStyleSheet(get_main_window_stylesheet())
    coordinator = MainWindowCoordinator(panel.window, presentation)
    page = coordinator._create_page("home", HomePage)
    panel.layout.addWidget(page)
    panel.window.resize(1290, 800)
    panel.window.show()
    panel.app.processEvents()
    return SimpleNamespace(
        values=values, presentation=presentation, page=page, state=state,
        button=page._rust_button, offer=coordinator.offer_rust_on_startup,
    )


def test_decline_once_and_keep_manual_entry(panel, home):
    button = home.button
    assert button.isVisible() and "Rust" in button.text()
    assert not button.icon().pixmap(button.iconSize()).isNull()
    label = home.page._backend_status_value
    assert label.width() >= label.fontMetrics().horizontalAdvance(label.text())
    assert button.geometry().right() < home.page._backend_card.width()
    assert button.width() >= button.sizeHint().width()
    panel.ask.return_value = panel.QMessageBox.StandardButton.No
    home.offer()
    assert "Rust" in panel.ask.call_args.args[2]
    assert panel.ask.call_args.args[-1] == panel.QMessageBox.StandardButton.No
    home.offer()
    panel.ask.assert_called_once()
    button.click()
    assert panel.ask.call_count == 2
    panel.api.install.assert_not_called()


def test_no_offer_while_busy_or_after_dismissal(panel, home):
    from dataclasses import replace

    home.page.render(replace(home.state, operation="update"))
    assert not home.button.isEnabled()
    home.offer()
    home.page.render(replace(home.state, pending_restart_version="next"))
    assert not home.button.isVisible()
    home.offer()
    home.page.render(home.state)
    home.presentation.app.pending_restart_version = "next"
    home.offer()
    home.presentation.app.pending_restart_version = ""
    assert "RUST_TRANSITION_OFFER_SEEN" not in home.values
    home.values["RUST_TRANSITION_OFFER_SEEN"] = True
    home.offer()
    panel.ask.assert_not_called()


def test_cancel_missing_code(panel, home, monkeypatch):
    monkeypatch.setattr(panel.ui.QInputDialog, "getText", Mock(return_value=("", False)))
    home.offer()
    panel.api.install.assert_not_called()
    assert "TESTER_CODE" not in home.values
    assert home.button.isEnabled()


def test_accept_home_offer_and_handoff(panel, home, monkeypatch):
    monkeypatch.setattr(panel.ui.QInputDialog, "getText", Mock(return_value=("fixture", True)))
    home.offer()
    wait_until(panel, lambda: hasattr(panel.window, "pending_rust_transition"))
    panel.ask.assert_called_once()
    panel.api.install.assert_called_once()
    assert home.values["TESTER_CODE"] == "fixture"
    assert panel.window.pending_rust_transition.operation_id == "a" * 32
    assert not panel.window.isVisible()


def test_home_progress_and_retry_on_failure(panel, home):
    home.values["TESTER_CODE"] = "fixture"
    release = threading.Event()

    def install(root, progress):
        progress("Rust 42%")
        release.wait(5)
        raise OSError("download")

    panel.api.install.side_effect = install
    home.button.click()
    dialog = panel.window.findChild(panel.ui._TransitionProgress)
    try:
        wait_until(panel, lambda: dialog.bar.value() == 42)
        assert dialog.isVisible() and dialog.isModal()
        dialog.reject()
        assert dialog.isVisible()
    finally:
        release.set()
    wait_until(panel, lambda: panel.ui.show_error.called)
    assert panel.window.isVisible() and home.button.isEnabled()
    assert not hasattr(panel.window, "pending_rust_transition")
