from __future__ import annotations

import base64

import qtawesome as qta

from PyQt6.QtCore import QBuffer, QEvent, QIODevice, QPoint, QRectF, QSize, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QColor, QIcon, QKeyEvent, QPainter, QPixmap
from PyQt6.QtWidgets import (
    QApplication,
    QDialog,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QAbstractSlider,
    QSizePolicy,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from localization.live import register, tr_set
from ui.chat.chat_widget import ChatWidget
from ui.chat.dialogue_presentation import format_conversation_title, format_runtime_source
from ui.chat.message_widget import MessageWidget
from domain.hardcore_chat import HARDCORE_CHAT_PAGE_SIZE, HardcoreReplyRef
from ui.widgets.chat_panel_presentation import (
    ChatCaptureScreenRequested,
    ChatClearStagedRequested,
    ChatHardcorePageRequested,
    ChatHistorySelected,
    ChatSandboxPerspectiveSelected,
    ChatHardcorePerspectiveSelected,
    ChatHardcoreReplyContextLoaded,
    ChatHardcoreReplyContextRequested,
    ChatImagesStaged,
    ChatInputChanged,
    ChatMicrophoneToggled,
    ChatRefreshHardcore,
    ChatOpenHistoryRequested,
    ChatPanelActions,
    ChatPanelActivated,
    ChatPanelState,
    ChatShowError,
    ChatStageFilesRequested,
    ChatStageImageRequested,
    ChatStagedCleared,
    hardcore_perspective_items,
    sandbox_perspective_items,
)
from ui.widgets.image_preview_widget import ImagePreviewBar
from ui.widgets.mita_status_widget import MitaStatusWidget
from ui.widgets.microphone_button import MicrophoneButton
from ui.widgets.tr_combobox import TRQComboBox
from utils import _


class ChatPanel(QWidget):
    """Passive chat surface driven by ``ChatPanelViewModel``.

    The widget owns only Qt presentation state. Application operations are
    represented by typed intents or the narrow shell actions supplied by the
    composition root; no state is exported by mutating the parent window.
    """

    history_view_changed = pyqtSignal(bool)

    def __init__(
        self,
        parent: QWidget,
        view_model,
        actions: ChatPanelActions,
    ) -> None:
        super().__init__(parent)
        self._view_model = view_model
        self._actions = actions
        self._state: ChatPanelState = view_model.state
        self._open_hardcore_context: tuple[QDialog, HardcoreReplyRef, int, str] | None = None
        self._staged_images: list[bytes] = []
        self._conversation_title_label: QLabel | None = None
        self._conversation_source_label: QLabel | None = None
        self.image_preview_bar: ImagePreviewBar | None = None

        self.attach_button: QPushButton
        self.user_entry: QTextEdit
        self.send_screen_button: QPushButton
        self.send_button: QPushButton
        self.composer_bar: QFrame
        self.composer_warning: QFrame
        self.composer_warning_label: QLabel
        self.token_count_label: QLabel
        self.attachment_label: QLabel
        self.clear_attach_btn: QPushButton
        self.chat_window: ChatWidget
        self.scroll_to_bottom_btn = None
        self.scroll_to_bottom_anim = None
        self.mita_status: MitaStatusWidget

        self.setObjectName("ChatWorkspace")
        self._build_ui()
        register(self, lambda widget: widget._retranslate_hardcore())
        self._view_model.state_changed.connect(self.render)
        self._view_model.effect_emitted.connect(self._handle_effect)
        self.destroyed.connect(lambda *_: self._view_model.close())
        self.render(self._state)
        self._actions.surface_ready(self)

    @property
    def read_only(self) -> bool:
        return self._state.read_only

    @property
    def show_hardcore(self) -> bool:
        return self._state.show_hardcore

    @property
    def sandbox_history_character(self) -> str:
        return self._state.sandbox_history_character

    @property
    def show_sandbox_all(self) -> bool:
        return self._state.show_sandbox_all

    @property
    def history_guard(self) -> tuple:
        source = (id(self), self._state.profile_id, self._state.session_selection)
        return (source, self._state.mode_revision, self._state.show_scoped_sandbox)

    @property
    def staged_images(self) -> list[bytes]:
        return self._staged_images

    def staged_images_snapshot(self) -> list[bytes]:
        return list(self._staged_images)

    def render(self, state: ChatPanelState) -> None:
        old = self._state
        self._state = state
        if old.profile_id != state.profile_id:
            self.user_entry.clear()
            self._staged_images.clear()
            self.image_preview_bar.clear()
            self.image_preview_bar.hide()
            self.chat_window.clear_messages()
        if self._open_hardcore_context is not None:
            dialog, ref, revision, owner = self._open_hardcore_context
            if dialog.isVisible() and not self._hardcore_context_current(ref, revision, owner):
                dialog.reject()
        if self._conversation_title_label is not None:
            self._conversation_title_label.setText(
                format_conversation_title(state.dialogue_snapshot, state.character_id)
            )
        if self._conversation_source_label is not None:
            source_label = format_runtime_source(state.dialogue_snapshot)
            self._conversation_source_label.setText(source_label)
            self._conversation_source_label.setVisible(bool(source_label))
        read_only = state.read_only
        show_hardcore = state.show_hardcore
        reload_sandbox = not show_hardcore and old.mode_revision != state.mode_revision
        if reload_sandbox:
            self.chat_window.clear_messages()
        if self._conversation_title_label is not None:
            self._sandbox_mode.setChecked(not show_hardcore)
            self._hardcore_mode.setChecked(show_hardcore)
            self._history_button.setVisible(not state.read_only and not state.show_scoped_sandbox)
            self._composer.setVisible(not read_only)
            self.chat_window.setVisible(not show_hardcore)
            self._hardcore_chat.setVisible(show_hardcore)
            self._hardcore_perspective.setVisible(
                bool(state.hardcore_roster) if show_hardcore else
                bool(state.sandbox_history_characters)
            )
            self._read_only_notice.setVisible(read_only)
            self._read_only_notice.setText(
                _("Выберите Миту, чтобы отправить сообщение.", "Select a Mita to send a message.")
                if state.show_sandbox_all and not (state.hardcore_active and state.hardcore_live)
                else _("Только чтение.", "Read-only.")
            )
            self._hardcore_chat.set_jump_to_latest(
                self._show_latest_hardcore if show_hardcore and state.hardcore_cursor is not None else None
            )
            if show_hardcore:
                self._conversation_title_label.setText(_("История", "History"))
                self._conversation_source_label.hide()
                self._render_hardcore_perspectives(state)
                self._render_hardcore_messages(state)
            elif self._shown_hardcore_rows:
                self._hardcore_scroll_timer.stop()
                self._hardcore_scroll_restore = None, False, 0, None
                self._hardcore_chat.clear_messages()
                self._shown_hardcore_rows = ()
                self._hardcore_scroll_scope = None
                self._last_older_request = None
            if state.show_scoped_sandbox:
                self._conversation_title_label.setText(
                    _("История", "History") if read_only else state.sandbox_history_character
                )
                self._conversation_source_label.hide()
            if not show_hardcore:
                self._render_sandbox_perspectives(state)
        self.composer_warning_label.setText(
            state.warning
        )
        self.composer_bar.setVisible(not state.blocked and not state.read_only)
        self.composer_warning.setVisible(state.blocked)
        cancel_mode = state.active_generation_count > 0 and not read_only and not state.show_scoped_sandbox
        self._set_send_button_mode(cancel_mode)
        self.send_button.setEnabled(not state.read_only and (cancel_mode or state.can_submit))
        self.user_entry.setReadOnly(state.read_only)
        self.attach_button.setEnabled(not state.read_only and not state.show_scoped_sandbox)
        self.send_screen_button.setEnabled(not state.read_only and not state.show_scoped_sandbox)
        self._render_microphone(state)
        if old.mode_revision != state.mode_revision:
            self.history_view_changed.emit(read_only)
        if reload_sandbox and self._actions.enter_sandbox_view is not None:
            self._actions.enter_sandbox_view()

    def _retranslate_hardcore(self) -> None:
        if self.read_only:
            self.render(self._state)

    def _render_hardcore_perspectives(self, state: ChatPanelState) -> None:
        selector = self._hardcore_perspective
        roster = state.hardcore_roster
        key = ("hardcore", roster)
        if key != self._shown_hardcore_roster:
            selector.set_items(hardcore_perspective_items(roster), current=state.hardcore_owner)
            self._shown_hardcore_roster = key
        else:
            selector.set_current_value(state.hardcore_owner)

    def _render_sandbox_perspectives(self, state: ChatPanelState) -> None:
        selector = self._hardcore_perspective
        characters = state.sandbox_history_characters
        current = "" if state.show_sandbox_all else (
            state.sandbox_history_character if state.show_scoped_sandbox else state.character_id
        )
        key = ("sandbox", characters)
        if key != self._shown_hardcore_roster:
            self._shown_hardcore_roster = key
            selector.set_items(sandbox_perspective_items(characters), current=current)
        else:
            selector.set_current_value(current)

    def _select_hardcore_perspective(self, _index: int) -> None:
        value = str(self._hardcore_perspective.current_value() or "")
        if self._state.show_hardcore:
            self._view_model.dispatch(ChatHardcorePerspectiveSelected(value))
        else:
            self._view_model.dispatch(ChatSandboxPerspectiveSelected(value))

    def _show_latest_hardcore(self) -> None:
        self._view_model.dispatch(ChatHardcorePageRequested(older=False))

    def _request_older_at_top(self, position: int) -> bool:
        state = self._state
        if (not state.show_hardcore or not self._shown_hardcore_rows or state.hardcore_loading_older
                or state.hardcore_older is None or position > 36):
            return False
        key = (state.mode_revision, state.hardcore_navigation_revision, state.hardcore_older)
        if self._last_older_request == key:
            return False
        self._last_older_request = key
        self._view_model.dispatch(ChatHardcorePageRequested(older=True))
        return True

    def _release_hardcore_anchor(self) -> None:
        if self._hardcore_scroll_restore[3] is not None:
            self._hardcore_scroll_timer.stop()
            self._hardcore_scroll_restore = None, False, 0, None

    def _hardcore_layout_changed(self, *_range) -> None:
        if self._hardcore_scroll_restore[3] is not None:
            # The scroll area's content/range can settle a frame after adding
            # wrapping bubbles. Reapply the same anchor until real user input.
            self._hardcore_scroll_timer.start(0)

    def _hardcore_scroll_action(self, action: int) -> None:
        self._release_hardcore_anchor()
        bar = self._hardcore_chat.verticalScrollBar()
        slider_action = QAbstractSlider.SliderAction
        if action in (slider_action.SliderSingleStepSub.value, slider_action.SliderPageStepSub.value,
                      slider_action.SliderToMinimum.value) or (
            action == slider_action.SliderMove.value and bar.sliderPosition() <= bar.value()
        ):
            self._request_older_at_top(bar.sliderPosition())

    def _render_hardcore_messages(self, state: ChatPanelState) -> None:
        chat = self._hardcore_chat
        presentation = (
            state.chat_font_size, state.chat_max_bubble_width, state.show_chat_timestamps,
            str(_("Вы", "You")),
        )
        old = self._shown_hardcore_rows
        scope = (state.mode_revision, state.hardcore_owner, state.hardcore_projection_id)
        scope_changed = self._hardcore_scroll_scope != scope
        self._hardcore_scroll_scope = scope
        if scope_changed:
            self._hardcore_cleared_through = 0
        messages = tuple(row for row in state.hardcore_transcript if row.sequence > self._hardcore_cleared_through)
        restyle = scope_changed or self._hardcore_presentation != presentation
        if messages == old and not restyle:
            return

        bar = chat.verticalScrollBar()
        follow_end = not old or bar.value() >= bar.maximum() - 20
        old_position = bar.value()
        anchor = None
        prepend = False
        additions = messages
        # Prepend the older slice without moving the message being read. The
        # tail outside our two-page window may be dropped, not the top anchor.
        if not restyle and old and messages and old[0] in messages[1:]:
            offset = messages.index(old[0])
            common = min(len(old), len(messages) - offset)
            if old[:common] == messages[offset:] and common:
                anchor = chat.scroll_anchor()
                follow_end = False
                chat.hold_scroll_position()
                chat.remove_last_n_widgets(len(old) - common)
                additions = reversed(messages[:offset])
                prepend = True
        if not prepend:
            # Regular polling appends or slides the current page; keep widgets
            # that survive an authoritative refresh, including selections.
            start = 0
            if not restyle and old and messages and messages[0] in old:
                offset = old.index(messages[0])
                common = len(old) - offset
                if old[offset:] == messages[:common]:
                    chat.remove_first_n_widgets(offset)
                    start = common
            if not start:
                chat.clear_messages()
            additions = messages[start:]
        for _sequence, when, speaker, content, reply in additions:
            is_player = speaker == "Player"
            bubble = MessageWidget(
                role="user" if is_player else "assistant",
                speaker_name=presentation[3] if is_player else speaker,
                content_text=content,
                message_time=when,
                font_size=state.chat_font_size,
                max_bubble_width=state.chat_max_bubble_width,
                show_timestamp=state.show_chat_timestamps and bool(when),
                read_only=True,
                read_only_response_context=(
                    lambda _checked=False, ref=reply: self._view_model.dispatch(ChatHardcoreReplyContextRequested(ref))
                ) if reply is not None else None,
                parent=chat.get_layout_parent(),
            )
            chat.add_message_widget(bubble, at_start=prepend)
        self._shown_hardcore_rows = messages
        self._hardcore_presentation = presentation
        # Layout may change the scrollbar range asynchronously.
        self._hardcore_scroll_restore = scope, scope_changed or follow_end, old_position, anchor
        self._hardcore_scroll_timer.start(0)

    def _restore_hardcore_scroll(self) -> None:
        if not self.show_hardcore:
            return
        scope, follow_end, old_position, anchor = self._hardcore_scroll_restore
        if scope != self._hardcore_scroll_scope:
            return
        chat = self._hardcore_chat
        if follow_end:
            chat.scroll_to_bottom()
        elif not chat.restore_scroll_anchor(anchor):
            chat.verticalScrollBar().setValue(old_position)

    def _render_microphone(self, state: ChatPanelState) -> None:
        capture = state.capture
        listening = capture.active and capture.permitted
        self.microphone_button.setVisible(capture.enabled)
        self.microphone_button.setEnabled(
            not state.read_only and not state.show_scoped_sandbox
            and capture.ready and (not capture.active or state.capture_owned)
        )
        phase = "error" if capture.error else capture.phase
        if capture.error:
            caption = _("Ошибка микрофона · подробности при наведении", "Microphone error · hover for details")
        elif not capture.ready:
            caption = _("Подготовка микрофона…", "Preparing microphone…")
        elif not capture.permitted:
            caption = _("Мита говорит — микрофон на паузе", "Mita is speaking — microphone paused")
        elif capture.mode == "ptt":
            caption = _("Управление кнопкой в игре", "Controlled by the game button")
        elif capture.mode == "vad" and phase == "idle":
            caption = _("Постоянное слушание", "Always listening")
        else:
            captions = {
                "idle": _("Рация · нажмите микрофон, чтобы слушать", "Radio · click the microphone to listen"),
                "listening": _("Слушаю… Говорите, текст появится после паузы.", "Listening… Speak; text will appear after a pause."),
                "speech": _("Слышу речь…", "Speech detected…"),
                "recognizing": _("Распознаю…", "Transcribing…"),
                "error": _("Не удалось распознать · можно повторить", "Transcription failed · try again"),
            }
            caption = captions.get(phase, captions["idle"])
        show_capture_placeholder = capture.enabled and (phase != "idle" or not capture.ready or not capture.permitted)
        self.user_entry.setPlaceholderText(caption if show_capture_placeholder else _(
            "Напиши что-нибудь Мите…", "Write something to Mita…",
        ))
        self.microphone_button.setToolTip(
            (capture.error or caption) + "\n" + (
            _("Остановить слушание", "Stop listening") if listening and capture.mode == "radio" else
            _("Включить рацию", "Start radio listening") if capture.mode == "radio" else
            _("Настройки режима микрофона", "Microphone mode settings"))
        )
        self.microphone_button.set_capture_visual(active=listening, phase=phase)
        if bool(self.composer_bar.property("captureActive")) != listening:
            self.composer_bar.setProperty("captureActive", listening)
            self.composer_bar.style().unpolish(self.composer_bar)
            self.composer_bar.style().polish(self.composer_bar)

    def _on_microphone_clicked(self) -> None:
        if self.read_only:
            return
        if self._state.capture.mode != "radio":
            self._actions.open_settings("microphone")
        else:
            self._view_model.dispatch(ChatMicrophoneToggled())

    def _set_send_button_mode(self, cancel_mode: bool) -> None:
        if bool(self.send_button.property("cancelMode")) == cancel_mode:
            return
        self.send_button.setProperty("cancelMode", cancel_mode)
        if cancel_mode:
            self.send_button.setIcon(self._stop_icon())
            self.send_button.setIconSize(QSize(20, 20))
            self.send_button.setToolTip(_("Остановить генерацию", "Stop generation"))
        else:
            self.send_button.setIcon(
                qta.icon("fa6s.paper-plane", color="white", scale_factor=0.85)
            )
            self.send_button.setIconSize(QSize(18, 18))
            self.send_button.setToolTip(_("Отправить сообщение", "Send message"))
        self.send_button.style().unpolish(self.send_button)
        self.send_button.style().polish(self.send_button)

    @staticmethod
    def _stop_icon() -> QIcon:
        pixmap = QPixmap(20, 20)
        pixmap.fill(Qt.GlobalColor.transparent)
        painter = QPainter(pixmap)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor("#ffffff"))
        painter.drawRoundedRect(QRectF(2.0, 2.0, 16.0, 16.0), 3.0, 3.0)
        painter.end()
        return QIcon(pixmap)

    def _on_send_button_clicked(self) -> None:
        if self._state.read_only:
            return
        if self._state.active_generation_count > 0 and not self._state.show_scoped_sandbox:
            self._actions.cancel_active_generations()
            return
        self._send_if_available()

    def _send_if_available(self) -> None:
        if self._state.can_submit:
            self._actions.send_message()

    def _hardcore_context_current(self, ref: HardcoreReplyRef, revision: int, owner: str) -> bool:
        # The existing transcript projection carries the exact active actor epochs.
        # Do not invalidate an inspector for pagination or another actor's reset.
        state = self._state
        return (state.show_hardcore and state.mode_revision == revision and state.hardcore_owner == owner
                and state.hardcore_projection_id == ref.branch_id
                and any(owner_id == ref.owner_id for owner_id, _ in state.hardcore_roster))

    def _handle_effect(self, effect) -> None:
        if isinstance(effect, ChatHardcoreReplyContextLoaded):
            revision, owner = self._state.mode_revision, self._state.hardcore_owner
            if (self._open_hardcore_context is not None
                    or not self._hardcore_context_current(effect.ref, revision, owner)):
                return
            if effect.data is None:
                QMessageBox.information(
                    self, _("Контекст ответа недоступен", "Response context unavailable"),
                    _("Для этого сообщения нет доступных сведений о контексте.",
                      "No context details are available for this message."),
                )
                return
            from ui.dialogs.context_viewer_dialog import ContextViewerDialog

            dialog = ContextViewerDialog(
                effect.data, parent=self, initial_tab="response",
                response_only=not bool(effect.data.get("messages")),
            )
            dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
            self._open_hardcore_context = (dialog, effect.ref, revision, owner)
            try:
                dialog.exec()
            finally:
                self._open_hardcore_context = None
            return
        if isinstance(effect, ChatImagesStaged):
            for image in effect.images:
                payload = bytes(image)
                self._staged_images.append(payload)
                self.image_preview_bar.add_image(payload)
            self.image_preview_bar.setVisible(bool(self._staged_images))
            self._dispatch_input_state()
            return
        if isinstance(effect, ChatStagedCleared):
            self.clear_staged_images_view()
            return
        if isinstance(effect, ChatShowError):
            QMessageBox.warning(self, effect.title, effect.message)

    def on_activated(self) -> None:
        self._view_model.dispatch(ChatPanelActivated())

    def refresh_state(self) -> None:
        self._view_model.dispatch(ChatPanelActivated())

    def clear_staged_images(self) -> None:
        self._view_model.dispatch(ChatClearStagedRequested())

    def clear_staged_images_view(self) -> None:
        self._staged_images.clear()
        self.image_preview_bar.clear()
        self.image_preview_bar.hide()
        self._dispatch_input_state()

    def reposition_status(self) -> None:
        viewport = self.chat_window.viewport().rect()
        x = viewport.width() - self.mita_status.width() - 20
        y = viewport.height() - self.mita_status.height() - 20
        self.mita_status.move(self.chat_window.mapToParent(QPoint(x, y)))

    def reposition_scroll_button(self) -> None:
        reposition = getattr(self.chat_window, "_reposition_scroll_button", None)
        if callable(reposition):
            reposition()

    def eventFilter(self, obj, event):
        chat_window = getattr(self, "chat_window", None)
        user_entry = getattr(self, "user_entry", None)
        hardcore_chat = getattr(self, "_hardcore_chat", None)
        if hardcore_chat is not None:
            if obj == hardcore_chat.get_layout_parent() and event.type() == QEvent.Type.LayoutRequest:
                self._hardcore_layout_changed()
            elif obj == hardcore_chat.viewport() and event.type() == QEvent.Type.Wheel:
                self._release_hardcore_anchor()
                if ((event.angleDelta().y() > 0 or event.pixelDelta().y() > 0)
                        and self._request_older_at_top(hardcore_chat.verticalScrollBar().value())):
                    return True  # Do not also trigger the scrollbar action for this gesture.
        if (
            chat_window is not None
            and obj == chat_window.viewport()
            and event.type() in (QEvent.Type.Resize, QEvent.Type.Paint)
        ):
            self.reposition_scroll_button()
        elif (
            chat_window is not None
            and obj == chat_window
            and event.type() == QEvent.Type.Resize
        ):
            self.reposition_status()
        elif (
            user_entry is not None
            and obj == user_entry
            and event.type() == QEvent.Type.KeyPress
        ):
            if not isinstance(event, QKeyEvent):
                return super().eventFilter(obj, event)
            key = event.key()
            modifiers = event.modifiers()
            paste_shortcut = (
                key == Qt.Key.Key_V
                and modifiers
                & (
                    Qt.KeyboardModifier.ControlModifier
                    | Qt.KeyboardModifier.MetaModifier
                )
            ) or (
                key == Qt.Key.Key_Insert
                and modifiers & Qt.KeyboardModifier.ShiftModifier
            )
            if not self._state.read_only and paste_shortcut and self._stage_clipboard_image():
                return True
            if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter) and not (
                modifiers & Qt.KeyboardModifier.ShiftModifier
            ):
                self._send_if_available()
                return True
        return super().eventFilter(obj, event)

    def _dispatch_input_state(self) -> None:
        self._view_model.dispatch(
            ChatInputChanged(
                bool(self.user_entry.toPlainText().strip()),
                len(self._staged_images),
            )
        )

    def _adjust_input_height(self) -> None:
        height = int(self.user_entry.document().size().height() + 10)
        self.user_entry.setFixedHeight(max(36, min(height, 80)))

    def _open_block_settings(self) -> None:
        self._actions.open_settings(self._state.settings_category or "api")

    def _open_character_history(self) -> None:
        self._view_model.dispatch(
            ChatOpenHistoryRequested(str(self._state.character_id or ""))
        )

    def _attach_images(self) -> None:
        if self.read_only:
            return
        paths, _selected_filter = QFileDialog.getOpenFileNames(
            self,
            _("Выберите изображения", "Select Images"),
            "",
            _(
                "Файлы изображений (*.png *.jpg *.jpeg *.webp *.bmp *.gif)",
                "Image Files (*.png *.jpg *.jpeg *.webp *.bmp *.gif)",
            ),
        )
        if paths:
            self._view_model.dispatch(ChatStageFilesRequested(tuple(paths)))

    def _stage_clipboard_image(self) -> bool:
        clipboard = QApplication.clipboard()
        if not clipboard.mimeData().hasImage():
            return False
        image = clipboard.image()
        if image.isNull():
            return False
        buffer = QBuffer()
        buffer.open(QIODevice.OpenModeFlag.WriteOnly)
        image.save(buffer, "PNG")
        self._view_model.dispatch(ChatStageImageRequested(bytes(buffer.data())))
        return True

    def _remove_staged_image(self, index: int) -> None:
        if self.read_only or not 0 <= index < len(self._staged_images):
            return
        self._staged_images.pop(index)
        self.image_preview_bar.remove_at(index)
        self.image_preview_bar.setVisible(bool(self._staged_images))
        self._dispatch_input_state()

    def _show_full_image(self, image_data) -> None:
        if isinstance(image_data, str) and image_data.startswith("data:image"):
            try:
                image_data = base64.b64decode(image_data.split(",", 1)[1])
            except Exception:
                return
        if isinstance(image_data, (bytes, bytearray)):
            self._actions.show_image(bytes(image_data))

    def _build_conversation_strip(self) -> QFrame:
        strip = QFrame()
        strip.setObjectName("ChatConversationStrip")
        layout = QHBoxLayout(strip)
        layout.setContentsMargins(14, 8, 14, 8)
        layout.setSpacing(10)

        heart = QLabel()
        heart.setPixmap(qta.icon("fa6s.heart", color="#ff7eb6").pixmap(14, 14))
        layout.addWidget(heart, 0, Qt.AlignmentFlag.AlignVCenter)

        title = QLabel("")
        title.setObjectName("ChatStripTitle")
        title.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        title.setMinimumWidth(125)
        layout.addWidget(title, 1, Qt.AlignmentFlag.AlignVCenter)
        self._conversation_title_label = title

        source_label = QLabel("")
        source_label.setObjectName("ChatStripSourceBadge")
        source_label.setVisible(False)
        layout.addWidget(source_label, 0, Qt.AlignmentFlag.AlignVCenter)
        self._conversation_source_label = source_label
        mode_switch = QFrame()
        mode_switch.setObjectName("ChatHistoryModeSwitch")
        tr_set(mode_switch, "Источник истории", "History source", "setToolTip")
        modes = QHBoxLayout(mode_switch)
        modes.setContentsMargins(2, 2, 2, 2)
        modes.setSpacing(2)
        layout.addWidget(mode_switch, 0, Qt.AlignmentFlag.AlignVCenter)
        for label_ru, label_en, hardcore in (("Песочница", "Sandbox", False), ("Хардкор", "Hardcore", True)):
            button = tr_set(QPushButton(), label_ru, label_en, "setText")
            button.setObjectName("ChatHistoryMode")
            button.setCheckable(True)
            button.setAutoExclusive(True)
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            button.clicked.connect(lambda _, mode=hardcore: self._view_model.dispatch(ChatHistorySelected(mode)))
            modes.addWidget(button)
            if hardcore:
                self._hardcore_mode = button
            else:
                self._sandbox_mode = button

        self._hardcore_perspective = TRQComboBox()
        self._hardcore_perspective.setObjectName("ChatCharacterCombo")
        self._hardcore_perspective.setMinimumWidth(120)
        tr_set(self._hardcore_perspective, "Чью историю показать", "Choose whose history to show", "setToolTip")
        self._shown_hardcore_roster = None
        self._hardcore_perspective.currentIndexChanged.connect(self._select_hardcore_perspective)
        layout.addWidget(self._hardcore_perspective, 0, Qt.AlignmentFlag.AlignVCenter)

        history_button = QPushButton()
        self._history_button = history_button
        tr_set(history_button, "История", "History", "setText")
        history_button.setObjectName("ChatStripGhostButton")
        history_button.setIcon(qta.icon("fa6s.database", color="#ffd2ec"))
        history_button.setCursor(Qt.CursorShape.PointingHandCursor)
        tr_set(
            history_button,
            "Открыть базу истории персонажа",
            "Open character history database",
            "setToolTip",
        )
        history_button.clicked.connect(self._open_character_history)
        layout.addWidget(history_button, 0, Qt.AlignmentFlag.AlignVCenter)

        refresh_button = QPushButton()
        tr_set(refresh_button, "Обновить", "Refresh", "setText")
        refresh_button.setObjectName("ChatStripGhostButton")
        refresh_button.setIcon(qta.icon("fa6s.rotate", color="#ffd2ec"))
        refresh_button.setCursor(Qt.CursorShape.PointingHandCursor)
        refresh_button.clicked.connect(self._refresh_history)
        layout.addWidget(refresh_button, 0, Qt.AlignmentFlag.AlignVCenter)

        clear_button = QPushButton()
        self._clear_button = clear_button
        tr_set(clear_button, "Очистить", "Clear", "setText")
        tr_set(clear_button, "Убрать сообщения с экрана", "Clear messages from the screen", "setToolTip")
        clear_button.setObjectName("ChatStripGhostButton")
        clear_button.setIcon(qta.icon("fa6s.trash", color="#ffd2ec"))
        clear_button.setCursor(Qt.CursorShape.PointingHandCursor)
        clear_button.clicked.connect(self._clear_chat_display)
        layout.addWidget(clear_button, 0, Qt.AlignmentFlag.AlignVCenter)
        return strip

    def _clear_chat_display(self) -> None:
        if not self.show_hardcore:
            self._actions.clear_chat()
            return
        if self._state.hardcore_transcript:
            self._hardcore_cleared_through = self._state.hardcore_transcript[-1].sequence
            self._render_hardcore_messages(self._state)

    def _refresh_history(self) -> None:
        if self.show_hardcore:
            cleared = bool(self._hardcore_cleared_through)
            self._view_model.dispatch(ChatRefreshHardcore(reload=cleared))
            if cleared:
                self._hardcore_cleared_through = 0
                self._render_hardcore_messages(self._state)
        else:
            self._actions.reload_history()

    def _build_composer(self) -> QWidget:
        wrapper = QWidget()
        wrapper.setObjectName("ChatComposerWrapper")
        layout = QVBoxLayout(wrapper)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)

        self.composer_bar = QFrame()
        self.composer_bar.setObjectName("ChatComposerBar")
        bar_layout = QHBoxLayout(self.composer_bar)
        bar_layout.setContentsMargins(12, 6, 6, 6)
        bar_layout.setSpacing(4)

        self.attach_button = QPushButton(
            qta.icon("fa6s.paperclip", color="#a0a0b4", scale_factor=0.75), ""
        )
        self.attach_button.setObjectName("ChatComposerIconBtn")
        self.attach_button.clicked.connect(self._attach_images)
        self.attach_button.setFixedSize(32, 32)
        self.attach_button.setCursor(Qt.CursorShape.PointingHandCursor)
        tr_set(
            self.attach_button,
            "Прикрепить изображения",
            "Attach images",
            "setToolTip",
        )
        bar_layout.addWidget(self.attach_button, 0, Qt.AlignmentFlag.AlignVCenter)

        self.user_entry = QTextEdit()
        self.user_entry.setMinimumHeight(24)
        self.user_entry.setMaximumHeight(80)
        self.user_entry.setFixedHeight(36)
        tr_set(
            self.user_entry,
            "Напиши что-нибудь Мите…",
            "Write something to Mita…",
            "setPlaceholderText",
        )
        self.user_entry.setStyleSheet(
            "QTextEdit { background-color: transparent; border: none; "
            "color: #f7edf5; padding: 4px 2px; }"
            "QTextEdit:focus { background-color: transparent; border: none; }"
        )
        self.user_entry.textChanged.connect(self._adjust_input_height)
        self.user_entry.textChanged.connect(self._dispatch_input_state)
        self.user_entry.installEventFilter(self)
        bar_layout.addWidget(self.user_entry, 1)

        self.send_screen_button = QPushButton(
            qta.icon("fa6s.camera", color="#a0a0b4", scale_factor=0.75), ""
        )
        self.send_screen_button.setObjectName("ChatComposerIconBtn")
        self.send_screen_button.clicked.connect(
            lambda: self._view_model.dispatch(ChatCaptureScreenRequested())
        )
        self.send_screen_button.setFixedSize(32, 32)
        self.send_screen_button.setCursor(Qt.CursorShape.PointingHandCursor)
        tr_set(
            self.send_screen_button,
            "Сделать скриншот экрана",
            "Take screenshot",
            "setToolTip",
        )
        bar_layout.addWidget(
            self.send_screen_button, 0, Qt.AlignmentFlag.AlignVCenter
        )

        self.microphone_button = MicrophoneButton()
        self.microphone_button.setAccessibleName(_("Микрофон — рация", "Microphone — radio"))
        self.microphone_button.clicked.connect(self._on_microphone_clicked)
        bar_layout.addWidget(self.microphone_button, 0, Qt.AlignmentFlag.AlignVCenter)

        self.send_button = QPushButton(
            qta.icon("fa6s.paper-plane", color="white", scale_factor=0.85), ""
        )
        self.send_button.setObjectName("ChatSendButtonPill")
        self.send_button.clicked.connect(self._on_send_button_clicked)
        self.send_button.setFixedSize(42, 42)
        self.send_button.setIconSize(QSize(18, 18))
        self.send_button.setCursor(Qt.CursorShape.PointingHandCursor)
        tr_set(
            self.send_button,
            "Отправить сообщение",
            "Send message",
            "setToolTip",
        )
        bar_layout.addWidget(self.send_button, 0, Qt.AlignmentFlag.AlignVCenter)
        layout.addWidget(self.composer_bar)

        self.image_preview_bar = ImagePreviewBar(wrapper)
        self.image_preview_bar.thumbnail_clicked.connect(self._show_full_image)
        self.image_preview_bar.remove_requested.connect(self._remove_staged_image)
        self.image_preview_bar.hide()
        layout.addWidget(self.image_preview_bar)

        self.composer_warning = QFrame()
        self.composer_warning.setObjectName("ChatComposerBar")
        warning_layout = QHBoxLayout(self.composer_warning)
        warning_layout.setContentsMargins(12, 6, 6, 6)
        warning_layout.setSpacing(8)
        warning_icon = QLabel()
        warning_icon.setPixmap(
            qta.icon("fa6s.triangle-exclamation", color="#ffb454").pixmap(18, 18)
        )
        warning_layout.addWidget(warning_icon, 0, Qt.AlignmentFlag.AlignVCenter)
        self.composer_warning_label = QLabel("")
        self.composer_warning_label.setObjectName("ComposerWarningLabel")
        self.composer_warning_label.setWordWrap(True)
        self.composer_warning_label.setStyleSheet("color:#ffd2a0;")
        warning_layout.addWidget(
            self.composer_warning_label, 1, Qt.AlignmentFlag.AlignVCenter
        )
        warning_settings = QPushButton()
        warning_settings.setObjectName("ChatComposerIconBtn")
        warning_settings.setIcon(qta.icon("fa6s.gear", color="#ffd2ec"))
        warning_settings.setFixedSize(32, 32)
        warning_settings.setCursor(Qt.CursorShape.PointingHandCursor)
        warning_settings.clicked.connect(self._open_block_settings)
        warning_layout.addWidget(
            warning_settings, 0, Qt.AlignmentFlag.AlignVCenter
        )
        self.composer_warning.hide()
        layout.addWidget(self.composer_warning)

        token_row = QHBoxLayout()
        token_row.setContentsMargins(6, 0, 8, 0)
        token_row.addStretch()
        # Заглушка до первого пересчёта — без выдуманной стоимости в рублях
        # (реальное значение подставит update_token_count).
        self.token_count_label = QLabel(
            _(
                "Контекст: подсчёт…",
                "Context: estimating…",
            )
        )
        self.token_count_label.setObjectName("TokenCountLabel")
        token_row.addWidget(self.token_count_label)
        layout.addLayout(token_row)

        self.attachment_label = QLabel("")
        self.attachment_label.hide()
        self.clear_attach_btn = QPushButton("")
        self.clear_attach_btn.hide()
        return wrapper

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(12)
        layout.addWidget(self._build_conversation_strip())

        self.chat_window = ChatWidget()
        self.chat_window.setObjectName("ChatScrollArea")
        self.chat_window.installEventFilter(self)
        self.chat_window.viewport().installEventFilter(self)
        layout.addWidget(self.chat_window, 1)
        self.scroll_to_bottom_btn = self.chat_window._scroll_btn
        self.scroll_to_bottom_anim = self.chat_window._scroll_btn._opacity_anim
        self.mita_status = MitaStatusWidget(self.chat_window)

        # Keep the two timeline projections physically separate: live Sandbox
        # callbacks stay bound to chat_window and cannot write into Hardcore.
        self._hardcore_chat = ChatWidget(max_messages=2 * HARDCORE_CHAT_PAGE_SIZE)
        self._hardcore_chat.setObjectName("ChatHardcoreConversation")
        self._shown_hardcore_rows = ()
        self._hardcore_cleared_through = 0
        self._hardcore_presentation = None
        self._hardcore_scroll_scope = None
        self._last_older_request = None
        self._hardcore_scroll_restore = None, True, 0, None
        self._hardcore_scroll_timer = QTimer(self)
        self._hardcore_scroll_timer.setSingleShot(True)
        self._hardcore_scroll_timer.timeout.connect(self._restore_hardcore_scroll)
        self._hardcore_chat.viewport().installEventFilter(self)
        self._hardcore_chat.get_layout_parent().installEventFilter(self)
        self._hardcore_chat.verticalScrollBar().actionTriggered.connect(self._hardcore_scroll_action)
        self._hardcore_chat.verticalScrollBar().rangeChanged.connect(self._hardcore_layout_changed)
        layout.addWidget(self._hardcore_chat, 1)
        self._read_only_notice = tr_set(QLabel(), "Только чтение.", "Read-only.")
        self._read_only_notice.setObjectName("ChatStripSourceBadge")
        layout.addWidget(self._read_only_notice)
        self._composer = self._build_composer()
        layout.addWidget(self._composer)
