"""Opt-in Rust installation and post-shutdown Launcher handoff."""
from __future__ import annotations

import json
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QApplication, QDialog, QInputDialog, QLabel, QLineEdit, QMessageBox,
    QProgressBar, QPushButton, QVBoxLayout,
)

from controllers.gui.async_runner import operation_running, run_async
from controllers.gui.qt_dispatch import dispatch_to_qt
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


def _failure_detail(detail):
    from rust_transition import HistoryImportError

    if not isinstance(detail, HistoryImportError):
        return str(detail)
    messages = {
        "VARIABLE": ("Проверьте размер, имя и формат переменных персонажей.",
                     "Check the size, name and format of character variables."),
        "MEMORY-DUPLICATE": ("У персонажа остались повторяющиеся воспоминания.",
                             "A character still has duplicate memories."),
        "MEMORY": ("Rust не принял запись памяти персонажа.", "Rust rejected a character memory."),
        "OBSERVER": ("Не удалось определить участника истории.", "Could not match a history participant."),
        "ARCHIVE-BYTES": ("Архив сессии слишком велик.", "The session archive is too large."),
        "LIMIT": ("Превышен лимит архива истории.", "The history archive exceeds an import limit."),
        "DISK": ("На диске закончилось место.", "The disk is full."),
        "DATABASE": ("Нарушена целостность базы истории.", "The history database is damaged."),
        "LOCKED": ("База занята. Закройте другие копии игры и лаунчера.",
                   "The database is busy. Close other instances of the game and launcher."),
        "ATTACHMENT": ("Ошибка переноса вложения.", "An attachment could not be imported."),
        "UNKNOWN": ("Rust остановил перенос истории.", "Rust stopped the history import."),
    }
    reason = _(*messages[detail.category])
    advice = _("История Python сохранена. Отправьте в баг-трекер только код со счётчиками ниже.",
               "Your Python history is intact. Send only the code and counts below to the bug tracker.")
    return f"{reason}\n{advice}\n\n{detail}"


def show_error(parent, detail):
    box = QMessageBox(parent)
    box.setTextFormat(Qt.TextFormat.PlainText)
    box.setIcon(QMessageBox.Icon.Critical)
    box.setWindowTitle(_("Переход на Rust", "Switch to Rust"))
    box.setText(_("Не удалось перейти на Rust.", "Could not switch to Rust."))
    box.setInformativeText(_failure_detail(detail))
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
    elif text == "History retry":
        text = _("Переношу крупные изображения в отдельный архив…", "Moving large images to a separate archive…")
    elif text == "History check":
        text = _("Проверка истории…", "Checking history…")
    elif text == "Settings …":
        text = _("Перенос настроек…", "Settings…")
    elif text == "History …":
        text = _("Перенос истории…", "History…")
    update(None, text)


def _ensure_tester_code(parent, settings):
    if str(settings.get("TESTER_CODE", "") or "").strip():
        return True
    code, accepted = QInputDialog.getText(
        parent, _("Код тестера", "Tester code"),
        _("Введите код тестера для распаковки Unity.", "Enter your tester code to extract Unity."),
        QLineEdit.EchoMode.Password,
    )
    if not accepted or not code.strip():
        return False
    settings.set("TESTER_CODE", code.strip())
    settings.save()
    return True


def _migration_summary(report):
    lines = []
    issues = report.get("python_settings", [])
    if set(issues) & {"profile_incomplete", "profile_incompatible"}:
        lines.append(_("Настройки и API остались в Python. Перед игрой настройте их в Rust.",
                       "Settings and API profiles remain in Python. Configure them in Rust before playing."))
    elif "preferences" in issues:
        lines.append(_("Проверьте настройки Rust. Часть параметров осталась в Python.",
                       "Review Rust settings. Some preferences remain in Python."))
    elif "language" in issues:
        lines.append(_("Выберите язык в Rust. Прежний язык не поддерживается.",
                       "Select a language in Rust. The previous language is unsupported."))
    legacy = report.get("python_archive", {})
    media = report.get("python_media", {})
    for count, ru, en in (
        (legacy.get("archived_variables"), "Переменных в python-knowledge-archive.sqlite3",
         "Variables in python-knowledge-archive.sqlite3"),
        (legacy.get("archived_memories"), "Несовместимых воспоминаний в архиве", "Incompatible memories archived"),
        (legacy.get("duplicate_memories"), "Повторов памяти в архиве", "Duplicate memories archived"),
        (legacy.get("remapped_memories"), "Обновлены номера воспоминаний", "Renumbered memories"),
        (media.get("external_images"), "Ссылок на внешние изображения осталось в Python",
         "External image references left in Python"),
        (media.get("archived_images"), "Изображений отдельно в python-images.sqlite3",
         "Images stored separately in python-images.sqlite3"),
    ):
        if count:
            lines.append(f"{_(ru, en)} — {count}")
    if lines:
        lines.append(_("Исходные данные Python сохранены. Отчёт и архивы находятся в TestTransition/UserData.",
                       "Original Python data is intact. Find the report and archives in TestTransition/UserData."))
    return "\n".join(lines)


def create_transition_button(
    contour, pending_restart, set_enabled, progress, hide_progress, *, settings, compact=False,
):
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

    button = QPushButton()
    if not compact:
        tr_set(button, "Попробовать Rust", "Try Rust")

    def failed(error):
        hide_progress()
        set_enabled(True)
        show_error(button, error)

    def installed(operation_id):
        try:
            path = root / "TestTransition/UserData/migration-report.json"
            summary = _migration_summary(json.loads(path.read_bytes()))
        except (OSError, ValueError, TypeError, AttributeError):
            summary = _("Не удалось прочитать отчёт. Проверьте перенос в Rust.",
                        "Could not read the migration report. Check the imported profile in Rust.")
        if summary:
            hide_progress()
            QMessageBox.information(button, _("Перенос завершён", "Transfer complete"), summary)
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
        window = button.window()
        if any(operation_running(window, name) for name in ("settings-update-install", "rust-transition")):
            QMessageBox.warning(button, title, _(
                "Дождитесь завершения установки.", "Wait for the current installation to finish.",
            ))
            return
        if not settings.get("RUST_TRANSITION_OFFER_SEEN", False):
            settings.set("RUST_TRANSITION_OFFER_SEEN", True)
            settings.save()
        answer = QMessageBox.question(
            button, title,
            _(
                "Вышла версия NeuroMita на Rust. Перейти?\n\nЭто тестовая версия. Сохраните игру и закройте Unity. Лаунчер скачает Rust и Unity, перенесёт настройки и историю, затем закроет Python. Перенос истории может быть неполным.",
                "NeuroMita is now available in Rust. Switch now?\n\nThis is a test build. Save your game and close Unity. The launcher will download Rust and Unity, import settings and history, then close Python. Some history may not transfer.",
            ),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        if not _ensure_tester_code(button, settings):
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


class _TransitionProgress(QDialog):
    def __init__(self, parent):
        super().__init__(parent)
        self.setWindowTitle(_("Переход на Rust", "Switch to Rust"))
        self.setWindowFlag(Qt.WindowType.WindowCloseButtonHint, False)
        self.setWindowModality(Qt.WindowModality.WindowModal)
        self.setMinimumWidth(390)
        layout = QVBoxLayout(self)
        self.label = QLabel()
        self.label.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.label)
        self.bar = QProgressBar()
        layout.addWidget(self.bar)

    def reject(self):
        # The installer has no safe cancellation point.
        pass

    def report(self, text):
        dispatch_to_qt(lambda: transition_progress(text, self._render))

    def _render(self, percent, text):
        self.label.setText(text)
        self.bar.setRange(0, 0 if percent is None else 100)
        if percent is not None:
            self.bar.setValue(percent)


def bind_home_transition(page, presentation):
    from services.update_contour import target_for_contour

    settings = presentation.settings
    contour = target_for_contour(settings.get("UPDATE_CONTOUR", "release")).contour
    dialog = None

    def pending():
        return bool(presentation.app.pending_restart_version)

    def set_enabled(enabled):
        nonlocal dialog
        button.setEnabled(enabled)
        if not enabled:
            dialog = _TransitionProgress(page.window())
            dialog.show()

    def clear():
        dialog.hide()
        dialog.deleteLater()

    button = create_transition_button(
        contour, pending, set_enabled, lambda text: dialog.report(text), clear, settings=settings, compact=True,
    )
    if button is None:
        return None

    page.set_rust_button(button)

    def offer():
        if (not button.isVisible() or not button.isEnabled() or pending()
                or QApplication.activeModalWidget() is not None
                or settings.get("RUST_TRANSITION_OFFER_SEEN", False)):
            return
        button.click()

    return offer
