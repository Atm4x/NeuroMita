"""Opt-in Rust installation and post-shutdown Launcher handoff."""
from __future__ import annotations

import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QMessageBox, QPushButton

from controllers.gui.async_runner import run_async
from localization.live import tr_set
from main_logger import logger
from utils import getTranslationVariant as _


@dataclass(frozen=True)
class Transition:
    root: Path
    operation_id: str

    def launch(self) -> None:
        from utils.app_restart import _detached_creation_flags

        subprocess.Popen(
            [
                str(self.root / "Launcher.exe"), "--test-transition", self.operation_id,
                "--wait-pid", str(os.getpid()),
            ],
            cwd=str(self.root),
            close_fds=True,
            creationflags=_detached_creation_flags(),
        )


def show_error(parent, detail):
    box = QMessageBox(parent)
    box.setTextFormat(Qt.TextFormat.PlainText)
    box.setIcon(QMessageBox.Icon.Critical)
    box.setWindowTitle(_("Переход на Rust", "Switch to Rust"))
    box.setText(_("Не удалось перейти на Rust.", "Could not switch to Rust."))
    box.setInformativeText(str(detail))
    box.exec()


def transition_progress(text, update):
    match = re.fullmatch(r"(Rust|Unity) (\d{1,3})%", text)
    if match:
        update(int(match[2]), text)
        return
    history = re.fullmatch(r"History (\d+) (\d+) (\d+)", text)
    if history:
        minutes, seconds = divmod(int(history[1]), 60)
        label = _("Перенос истории…", "History…")
        sessions = _("Сессий", "Sessions")
        events = _("Событий", "Events")
        text = f"{label} {minutes:02d}:{seconds:02d} · {sessions} {history[2]} · {events} {history[3]}"
    elif text == "History check":
        text = _("Проверка истории…", "Checking history…")
    elif text == "Settings …":
        text = _("Перенос настроек…", "Settings…")
    elif text == "History …":
        text = _("Перенос истории…", "History…")
    update(None, text)


def create_transition_button(contour, pending_restart, set_enabled, progress, hide_progress):
    base = os.environ.get("NEUROMITA_BASE_DIR")
    if contour != "test" or not base:
        return None

    root = Path(base)
    try:
        import rust_transition

        if not rust_transition.available(root):
            return None
    except Exception:
        logger.exception("Rust transition availability check failed")
        return None

    button = tr_set(QPushButton(), "Попробовать Rust", "Try Rust")

    def failed(error):
        hide_progress()
        set_enabled(True)
        show_error(button, error)

    def installed(operation_id):
        button.window().pending_rust_transition = Transition(root, operation_id)
        button.window().close()

    def install():
        launcher = root / "Launcher.exe"
        if not launcher.is_file():
            raise FileNotFoundError(str(launcher))
        operation_id = rust_transition.install(root, progress)
        if not isinstance(operation_id, str) or not re.fullmatch(r"[0-9a-f]{32}", operation_id):
            raise ValueError(_("Нет идентификатора операции.", "Missing operation ID."))
        return operation_id

    def confirm():
        title = _("Переход на Rust", "Switch to Rust")
        if pending_restart():
            QMessageBox.warning(button, title, _(
                "Сначала перезапустите Python для завершения обновления.",
                "Restart Python first to finish updating.",
            ))
            return
        answer = QMessageBox.question(
            button, title,
            _(
                "Скачать экспериментальную версию Rust? После установки Python закроется, и Launcher запустит переход. Перенос истории может быть неполным. Перед продолжением сохраните игру и закройте Unity.",
                "Download the experimental Rust version? After installation Python will close and Launcher will start the transition. History transfer may be incomplete. Save your game and close Unity before continuing.",
            ),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        set_enabled(False)
        progress(_("Подготовка Rust…", "Preparing Rust…"))
        try:
            task = run_async(button.window(), install, installed, failed,
                             name="rust-transition", policy="exclusive")
        except Exception as exc:
            failed(exc)
            return
        if task is None:
            failed(_("Не удалось начать установку.", "Could not start installation."))

    button.clicked.connect(confirm)
    return button
