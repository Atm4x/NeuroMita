from __future__ import annotations
from core.error_utils import format_exception

from typing import Any, Callable
import uuid

from PyQt6.QtCore import QTimer

from controllers.gui.intent_view_model import IntentViewModel
from core.events import Events, get_event_bus
from core.services import services, use
from managers.prompt_catalogue_manager import list_prompt_sets
from domain.hardcore_chat import HARDCORE_CHAT_PAGE_SIZE, HardcoreReplyRef, HardcoreTranscriptPage
from services.contracts import (
    ApiPresetService,
    CaptureService,
    CharacterRegistry,
    GenerationActivityService,
    SettingsService,
    ASRCaptureState,
    SpeechService,
)
from services.unity_sessions import UnitySessions
from services.desktop_access import desktop_hardcore_selected, desktop_history_only, desktop_revision
from ui.widgets.chat_panel_presentation import (
    ChatHardcorePageRequested,
    ChatHistorySelected,
    ChatSandboxPerspectiveSelected,
    ChatHardcorePerspectiveSelected,
    ChatHardcoreReplyContextLoaded,
    ChatHardcoreReplyContextRequested,
    ChatRefreshHardcore,
    ChatCaptureScreenRequested,
    ChatClearStagedRequested,
    ChatImagesStaged,
    ChatInputChanged,
    ChatMicrophoneToggled,
    ChatOpenHistoryRequested,
    ChatPanelActivated,
    ChatPanelState,
    ChatShowError,
    ChatStageFilesRequested,
    ChatStageImageRequested,
    ChatStagedCleared,
)
from utils import _


class ChatPanelViewModel(IntentViewModel[ChatPanelState]):
    def __init__(self, *, host: Any, backend_ready: Callable[[], bool], parent=None) -> None:
        sessions = services().get_optional(UnitySessions)
        super().__init__(ChatPanelState(
            profile_id=sessions.desktop_profile_id if sessions else "",
            session_selection=sessions.runtime.selection if sessions else None,
            hardcore_active=desktop_hardcore_selected(),
            hardcore_live=desktop_history_only(),
        ), parent)
        self._host = host
        self._backend_ready = backend_ready
        self._settings = use(SettingsService)
        self._bus = get_event_bus()
        self._capture_session = f"desktop:{uuid.uuid4().hex}"
        self._capture_generation = 0
        self._capture_requested = False
        self._sandbox_exit_target = ""
        self._capture_timer = QTimer(self)
        self._capture_timer.setInterval(800)
        self._capture_timer.timeout.connect(self._refresh_capture)
        self._capture_timer.start()
        self._hardcore_revision = None
        self._capture_timer.timeout.connect(self._refresh_hardcore_view)
        self.track_subscription(self._bus.subscribe(
            Events.Speech.ASR_CAPTURE_CHANGED, self._on_capture_changed, weak=False,
        ))
        for event_name in (
            Events.Character.CURRENT_CHANGED,
            Events.Character.DATA_RELOADED,
            Events.Character.HISTORY_CLEARED,
            Events.ApiPresets.PRESET_SAVED,
            Events.ApiPresets.PRESET_DELETED,
            Events.ApiPresets.PRESET_IMPORTED,
        ):
            self.track_subscription(
                self._bus.subscribe(event_name, self._on_dependency_changed, weak=False)
            )
        self.track_subscription(
            self._bus.subscribe(
                Events.Dialogue.RUNTIME_STATE_CHANGED,
                self._on_runtime_state_changed,
                weak=False,
            )
        )
        self.track_subscription(
            self._bus.subscribe(
                Events.Chat.GENERATION_ACTIVITY_CHANGED,
                self._on_generation_activity_changed,
                weak=False,
            )
        )
        self.track_subscription(
            self._settings.subscribe(
                self._on_setting_changed,
                keys=("AUTO_ATTACH_IMAGES", "ENABLE_CAMERA_CAPTURE", "LAST_API_PRESET_ID",
                      "MIC_ACTIVE", "ASR_INPUT_MODE", "CHAT_FONT_SIZE",
                      "CHAT_MAX_BUBBLE_WIDTH", "SHOW_CHAT_TIMESTAMPS"),
            )
        )

    def dispatch(self, intent: Any) -> None:
        if isinstance(intent, ChatPanelActivated):
            self._refresh_capture()
            self.refresh()
            self._refresh_hardcore_view()
            return
        if isinstance(intent, ChatHistorySelected):
            active = desktop_hardcore_selected()
            if (active != self.state.hardcore_active or intent.hardcore != self.state.show_hardcore
                    or desktop_history_only() != self.state.hardcore_live):
                self._set_history_view(active, intent.hardcore)
            self._refresh_hardcore_view()
            return
        if isinstance(intent, ChatSandboxPerspectiveSelected):
            self._select_sandbox_perspective(intent.character_id)
            return
        if isinstance(intent, ChatHardcorePerspectiveSelected):
            owner_id = intent.owner_id
            if (self.state.show_hardcore and self.state.hardcore_owner != owner_id
                    and (not owner_id or owner_id in dict(self.state.hardcore_roster))):
                self._hardcore_revision = None
                self.update_state(
                    hardcore_owner=owner_id, hardcore_transcript=(), hardcore_projection_id="",
                    hardcore_cursor=None, hardcore_older=None, hardcore_loading_older=False,
                    hardcore_navigation_revision=self.state.hardcore_navigation_revision + 1,
                )
                self._refresh_hardcore_view()
            return
        if isinstance(intent, ChatHardcorePageRequested):
            if not self.state.show_hardcore or (intent.older and self.state.hardcore_older is None):
                return
            cursor = self.state.hardcore_older if intent.older else None
            if cursor != self.state.hardcore_cursor:
                if not intent.older:
                    self._hardcore_revision = None
                self.update_state(
                    hardcore_cursor=cursor, hardcore_older=None, hardcore_loading_older=intent.older,
                    hardcore_transcript=self.state.hardcore_transcript if intent.older else (),
                    hardcore_navigation_revision=self.state.hardcore_navigation_revision + 1,
                )
                self._refresh_hardcore_view()
            return
        if isinstance(intent, ChatRefreshHardcore):
            if intent.reload and self.state.show_hardcore:
                self._hardcore_revision = None
                self.update_state(hardcore_transcript=(), hardcore_cursor=None, hardcore_older=None,
                                  hardcore_loading_older=False,
                                  hardcore_navigation_revision=self.state.hardcore_navigation_revision + 1)
            self._refresh_hardcore_view()
            return
        if isinstance(intent, ChatHardcoreReplyContextRequested):
            self._open_hardcore_reply_context(intent.ref)
            return
        sessions = services().get_optional(UnitySessions)
        if (self.state.read_only or desktop_history_only()
                or self.state.profile_id != (sessions.desktop_profile_id if sessions else "")
                or sessions is not None and self.state.session_selection != sessions.runtime.selection):
            return
        if isinstance(intent, ChatMicrophoneToggled):
            if not self.state.show_scoped_sandbox:
                self._toggle_microphone()
            return
        if isinstance(intent, ChatInputChanged):
            self._apply_input(intent.has_text, intent.staged_count)
            return
        if isinstance(intent, ChatClearStagedRequested):
            self._bus.emit(Events.Chat.CLEAR_STAGED_IMAGES)
            self.update_state(staged_count=0, can_send=self._calculate_can_send(self.state.has_text, 0))
            self.emit_effect(ChatStagedCleared())
            return
        if self.state.show_scoped_sandbox:
            return
        if isinstance(intent, ChatOpenHistoryRequested):
            self._open_history(intent.character_id)
            return
        if isinstance(intent, ChatStageFilesRequested):
            self._stage_files(intent.paths)
            return
        if isinstance(intent, ChatStageImageRequested):
            self._stage_images((bytes(intent.image_data),))
            return
        if isinstance(intent, ChatCaptureScreenRequested):
            self._capture_screen()

    def _select_sandbox_perspective(self, character_id: str) -> None:
        state = self.state
        if state.show_hardcore or (character_id and character_id not in state.sandbox_history_characters):
            return
        active = desktop_hardcore_selected()
        if active != state.hardcore_active:
            self._refresh_hardcore_view()
            return
        self._sandbox_exit_target = ""
        if not character_id:
            if not state.sandbox_all:
                self._release_history_capture()
                self.update_state(sandbox_all=True, mode_revision=state.mode_revision + 1)
            return
        if active:
            if state.sandbox_all or character_id != state.sandbox_history_character:
                self.update_state(sandbox_all=False, sandbox_history_character=character_id,
                                  mode_revision=state.mode_revision + 1)
            return
        registry = services().get_optional(CharacterRegistry)
        if registry is not None and character_id == registry.current_id():
            if state.sandbox_all:
                self.update_state(character_id=character_id, sandbox_all=False, mode_revision=state.mode_revision + 1)
            return
        if state.sandbox_all:
            self._sandbox_exit_target = character_id
        self._bus.emit(Events.Character.SET_CURRENT, {"character_id": character_id, "reload_data": True})

    def _release_history_capture(self) -> None:
        self._capture_requested = False
        speech = services().get_optional(SpeechService)
        if speech is not None:
            speech.release_radio_capture(self._capture_session)

    def _set_history_view(self, active: bool, selected: bool | None = None) -> None:
        sessions = services().get_optional(UnitySessions)
        profile = sessions.desktop_profile_id if sessions else ""
        changed = profile != self.state.profile_id
        live = desktop_history_only()
        if (active or selected or changed) and not self.state.read_only:
            self._release_history_capture()
        self._sandbox_exit_target = ""
        self._hardcore_revision = None
        characters = self.state.sandbox_history_characters
        character = "" if changed else self.state.sandbox_history_character
        registry = services().get_optional(CharacterRegistry)
        if registry is not None:
            characters = tuple(str(cid) for cid in registry.all_ids())
            if character not in characters:
                current = str(registry.current_id() or "")
                character = current if current in characters else next(iter(characters), "")
        self.update_state(
            hardcore_active=active,
            hardcore_live=live,
            hardcore_selected=selected, profile_id=profile,
            session_selection=sessions.runtime.selection if sessions else None,
            sandbox_all=False if changed else self.state.sandbox_all,
            has_text=False if changed else self.state.has_text,
            staged_count=0 if changed else self.state.staged_count,
            can_send=False if changed else self.state.can_send,
            sandbox_history_characters=characters,
            sandbox_history_character=character,
            mode_revision=self.state.mode_revision + 1,
            hardcore_transcript=(), hardcore_roster=(), hardcore_owner="",
            hardcore_cursor=None, hardcore_older=None, hardcore_projection_id="",
            hardcore_loading_older=False,
        )

    def _refresh_hardcore_view(self) -> None:
        active = desktop_hardcore_selected()
        live = desktop_history_only()
        sessions = services().get_optional(UnitySessions)
        selection = sessions.runtime.selection if sessions is not None else None
        previous_selection = self.state.session_selection
        profile = sessions.desktop_profile_id if sessions else ""
        if profile != self.state.profile_id:
            first_binding = previous_selection is None
            self._set_history_view(active)
            if not first_binding:
                self.refresh()
        elif active != self.state.hardcore_active:
            self._set_history_view(active)
        elif live != self.state.hardcore_live:
            self._set_history_view(active, self.state.hardcore_selected)
        elif previous_selection is not None and selection != previous_selection:
            self._set_history_view(active, self.state.hardcore_selected)
        elif self.state.show_scoped_sandbox and not self.state.sandbox_history_characters:
            registry = services().get_optional(CharacterRegistry)
            if registry is not None and registry.all_ids():
                self._set_history_view(active, self.state.hardcore_selected)
        if not self.state.show_hardcore:
            return
        transcript = not active
        mode_revision = self.state.mode_revision
        owner_id = self.state.hardcore_owner
        cursor = self.state.hardcore_cursor
        navigation_revision = self.state.hardcore_navigation_revision
        loading_older = self.state.hardcore_loading_older
        revision = self._hardcore_revision

        def worker():
            if sessions is None or services().get_optional(UnitySessions) is not sessions:
                return False, None, HardcoreTranscriptPage(), ()
            return sessions.desktop_hardcore_view(
                transcript=transcript, known_revision=None if loading_older else revision,
                actor_owner=owner_id, cursor=cursor,
            )

        def applied(result):
            if services().get_optional(UnitySessions) is not sessions:
                return
            active, new_revision, page, roster = result
            if (mode_revision, owner_id, cursor, navigation_revision, loading_older) != (
                self.state.mode_revision,
                self.state.hardcore_owner, self.state.hardcore_cursor, self.state.hardcore_navigation_revision,
                self.state.hardcore_loading_older,
            ):
                return
            if active != desktop_hardcore_selected():
                return
            if sessions is not None and not sessions.desktop_hardcore_revision_current(
                new_revision, transcript=transcript,
            ):
                return
            if owner_id and owner_id not in dict(roster):
                self._hardcore_revision = None
                self.update_state(
                    hardcore_owner="", hardcore_transcript=(), hardcore_roster=roster,
                    hardcore_projection_id="", hardcore_cursor=None, hardcore_older=None,
                    hardcore_loading_older=False,
                    hardcore_navigation_revision=self.state.hardcore_navigation_revision + 1,
                )
                self._refresh_hardcore_view()
                return
            if page is None:
                return
            # Merge only exact slices read from the same authorized snapshot.
            if (loading_older and page.cursor == cursor and revision and new_revision
                    and revision[:3] == new_revision[:3]):
                rows = {row.sequence: row for row in self.state.hardcore_transcript}
                rows.update((row.sequence, row) for row in page.rows)
                page = HardcoreTranscriptPage(
                    tuple(rows[key] for key in sorted(rows)[:2 * HARDCORE_CHAT_PAGE_SIZE]),
                    page.cursor, page.older,
                )
            self._hardcore_revision = new_revision
            self.update_state(
                hardcore_transcript=page.rows, hardcore_roster=roster,
                hardcore_cursor=page.cursor, hardcore_older=page.older,
                hardcore_projection_id=new_revision[0] if new_revision else "",
                hardcore_loading_older=False,
            )

        self.run_coalesced("desktop-hardcore-view", worker, applied)

    def _open_hardcore_reply_context(self, ref: HardcoreReplyRef) -> None:
        owner = self.state.hardcore_owner
        transcript = not self.state.hardcore_active
        mode_revision = self.state.mode_revision
        navigation_revision = self.state.hardcore_navigation_revision

        revision = desktop_revision()

        def still_visible():
            return (revision == desktop_revision() and self.state.show_hardcore and self.state.mode_revision == mode_revision
                    and transcript != desktop_hardcore_selected()
                    and self.state.hardcore_navigation_revision == navigation_revision
                    and self.state.hardcore_owner == owner
                    and any(row.reply == ref for row in self.state.hardcore_transcript))

        if not still_visible():
            return

        def worker():
            sessions = services().get_optional(UnitySessions)
            if sessions is not None:
                return sessions.desktop_hardcore_reply_details(ref, transcript=transcript, actor_owner=owner)

        def applied(data):
            if not still_visible():
                return
            if data is not None:
                # The worker may have finished before an amnesia reset, while
                # the next transcript refresh has not removed the old bubble yet.
                sessions = services().get_optional(UnitySessions)
                if sessions is None or not sessions.desktop_hardcore_reply_owner_current(
                    ref, transcript=transcript, actor_owner=owner,
                ):
                    return
            self.emit_effect(ChatHardcoreReplyContextLoaded(data, ref))

        self.run_latest("hardcore-reply-context", worker, applied, lambda _error: applied(None))

    def refresh(self) -> None:
        revision = desktop_revision()

        def worker():
            registry = use(CharacterRegistry)
            character_id = str(registry.current_id() or "")
            activity = services().get_optional(GenerationActivityService)
            active_count = activity.active_generation_count() if activity is not None else 0
            return (
                character_id,
                self._block_reason(character_id),
                bool(self._backend_ready()),
                active_count,
                tuple(str(cid) for cid in registry.all_ids()),
            )

        def applied(payload) -> None:
            if revision != desktop_revision():
                return
            character_id, reason, backend_ready, active_count, characters = payload
            warning, category = reason if reason is not None else ("", "api")
            state = self.state
            exit_all = (state.show_sandbox_all and not state.hardcore_active and not desktop_hardcore_selected()
                        and bool(character_id) and character_id == self._sandbox_exit_target)
            if exit_all:
                self._sandbox_exit_target = ""
            selected = state.sandbox_history_character
            self.update_state(
                character_id=character_id,
                sandbox_all=state.sandbox_all and not exit_all,
                sandbox_history_characters=characters,
                sandbox_history_character=selected if selected in characters else character_id,
                mode_revision=state.mode_revision + int(exit_all or (
                    state.show_scoped_sandbox and (characters != state.sandbox_history_characters)
                )),
                blocked=reason is not None,
                warning=warning,
                settings_category=category,
                backend_ready=backend_ready,
                active_generation_count=max(0, int(active_count)),
                can_send=self._calculate_can_send(
                    self.state.has_text,
                    self.state.staged_count,
                    backend_ready=backend_ready,
                    blocked=reason is not None,
                ),
                revision=self.state.revision + 1,
                chat_font_size=int(self._settings.get("CHAT_FONT_SIZE", 12)),
                chat_max_bubble_width=int(self._settings.get("CHAT_MAX_BUBBLE_WIDTH", 600)),
                show_chat_timestamps=bool(self._settings.get("SHOW_CHAT_TIMESTAMPS", True)),
            )

        self.run_coalesced("chat-composer-state", worker, applied)

    def _apply_input(self, has_text: bool, staged_count: int) -> None:
        count = max(0, int(staged_count))
        self.update_state(
            has_text=bool(has_text),
            staged_count=count,
            can_send=self._calculate_can_send(bool(has_text), count),
        )

    def _calculate_can_send(
        self,
        has_text: bool,
        staged_count: int,
        *,
        backend_ready: bool | None = None,
        blocked: bool | None = None,
    ) -> bool:
        ready = self.state.backend_ready if backend_ready is None else bool(backend_ready)
        is_blocked = self.state.blocked if blocked is None else bool(blocked)
        auto_images = bool(
            self._settings.get("AUTO_ATTACH_IMAGES", False)
            or self._settings.get("ENABLE_CAMERA_CAPTURE", False)
        )
        return bool(ready and not is_blocked and (has_text or staged_count > 0 or auto_images))

    def _block_reason(self, character_id: str) -> tuple[str, str] | None:
        try:
            presets = use(ApiPresetService)
            meta = presets.list_meta() or {}
            custom = meta.get("custom") or []
            has_selected = presets.current_id() is not None
            if not custom and not has_selected:
                return (
                    _(
                        "Нельзя отправлять сообщения: не настроен API-пресет. "
                        "Создайте или выберите пресет в настройках.",
                        "Can't send messages: no API preset configured. "
                        "Create or select a preset in settings.",
                    ),
                    "api",
                )
        except Exception:
            pass
        try:
            if character_id and not list_prompt_sets("Prompts", character_id):
                return (
                    _(
                        "Нельзя отправлять сообщения: у персонажа нет набора промптов "
                        "(папка Prompts). Восстановите промпты.",
                        "Can't send messages: character has no prompt set "
                        "(Prompts folder). Restore prompts.",
                    ),
                    "characters",
                )
        except Exception:
            pass
        return None

    def _open_history(self, character_id: str) -> None:
        cid = str(character_id or self.state.character_id).strip()
        if not cid:
            return
        try:
            from controllers.gui.character_settings_logic import open_db_viewer

            open_db_viewer(self._host, character_id=cid)
        except Exception as exc:
            self.emit_effect(ChatShowError("History", format_exception(exc)))

    _MAX_STAGED_FILE_BYTES = 32 * 1024 * 1024
    _MAX_STAGED_TOTAL_BYTES = 64 * 1024 * 1024
    _MAX_STAGED_FILES = 8
    _ALLOWED_IMAGE_SUFFIXES = frozenset(
        {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif"}
    )

    def _stage_files(self, paths: tuple[str, ...]) -> None:
        normalized = tuple(str(path) for path in paths if str(path).strip())
        if not normalized:
            return
        mode_revision = self.state.mode_revision
        revision = desktop_revision()

        def worker() -> tuple[bytes, ...]:
            import os
            from pathlib import Path

            images: list[bytes] = []
            if len(normalized) > self._MAX_STAGED_FILES:
                raise ValueError(
                    _(
                        "Слишком много вложений: {count}, максимум {limit}",
                        "Too many attachments: {count}, maximum {limit}",
                    ).format(count=len(normalized), limit=self._MAX_STAGED_FILES)
                )

            total_size = 0
            for path in normalized:
                suffix = Path(path).suffix.lower()
                if suffix not in self._ALLOWED_IMAGE_SUFFIXES:
                    raise ValueError(
                        _(
                            "Неподдерживаемый тип изображения: {name}",
                            "Unsupported image type: {name}",
                        ).format(name=os.path.basename(path))
                    )
                size = os.path.getsize(path)
                if size > self._MAX_STAGED_FILE_BYTES:
                    raise ValueError(
                        _(
                            "Файл слишком большой для вложения: {name} ({size:.1f} МБ, лимит {limit} МБ)",
                            "File is too large to attach: {name} ({size:.1f} MB, limit {limit} MB)",
                        ).format(
                            name=os.path.basename(path),
                            size=size / (1024 * 1024),
                            limit=self._MAX_STAGED_FILE_BYTES // (1024 * 1024),
                        )
                    )
                total_size += size
                if total_size > self._MAX_STAGED_TOTAL_BYTES:
                    raise ValueError(
                        _(
                            "Суммарный размер вложений превышает {limit} МБ",
                            "Total attachment size exceeds {limit} MB",
                        ).format(
                            limit=self._MAX_STAGED_TOTAL_BYTES // (1024 * 1024)
                        )
                    )
                with open(path, "rb") as stream:
                    payload = stream.read(self._MAX_STAGED_FILE_BYTES + 1)
                if len(payload) != size:
                    raise ValueError(
                        _(
                            "Файл изменился во время чтения: {name}",
                            "File changed while being read: {name}",
                        ).format(name=os.path.basename(path))
                    )
                images.append(payload)
            return tuple(images)

        def current():
            return self.state.mode_revision == mode_revision and revision == desktop_revision()

        self.run_exclusive(
            "chat-stage-files",
            worker,
            lambda images: self._stage_images(images) if current() else None,
            lambda error: self.emit_effect(ChatShowError("Images", format_exception(error))) if current() else None,
        )

    def _stage_images(self, images: tuple[bytes, ...]) -> None:
        if self.state.read_only or self.state.show_scoped_sandbox or desktop_hardcore_selected():
            return
        normalized = tuple(bytes(item) for item in images if item)
        if not normalized:
            return
        for image in normalized:
            self._bus.emit(Events.Chat.STAGE_IMAGE, {"image_data": image})
        count = self.state.staged_count + len(normalized)
        self.update_state(staged_count=count, can_send=self._calculate_can_send(self.state.has_text, count))
        self.emit_effect(ChatImagesStaged(normalized))

    def _capture_screen(self) -> None:
        revision = desktop_revision()
        mode_revision = self.state.mode_revision

        def worker() -> tuple[bytes, ...]:
            capture = services().get_optional(CaptureService)
            if capture is None:
                return ()
            frames = list(capture.capture_screen(1) or [])
            if not frames:
                return ()
            return tuple(bytes(frame) for frame in frames if frame)

        def applied(images: tuple[bytes, ...]) -> None:
            if (self.state.mode_revision != mode_revision or self.state.read_only
                    or revision != desktop_revision() or desktop_hardcore_selected()):
                return
            if not images:
                self.emit_effect(
                    ChatShowError(
                        _("Ошибка", "Error"),
                        _(
                            "Не удалось захватить экран. Убедитесь, что обработка изображений включена в настройках.",
                            "Failed to capture the screen. Make sure image analysis is enabled in settings.",
                        ),
                    )
                )
                return
            self._stage_images(images)

        self.run_exclusive("chat-screen-capture", worker, applied)

    def _on_dependency_changed(self, event: Any) -> None:
        self._post_ui(self.refresh)

    def _on_runtime_state_changed(self, event: Any) -> None:
        snapshot = getattr(event, "data", None)
        self._post_ui(lambda: self.update_state(dialogue_snapshot=snapshot))

    def _on_generation_activity_changed(self, event: Any) -> None:
        data = getattr(event, "data", None) or {}
        active_count = max(0, int(data.get("active_count", 0) or 0))
        self._post_ui(lambda: self.update_state(active_generation_count=active_count))

    def _on_setting_changed(self, change: Any) -> None:
        if change.key in ("MIC_ACTIVE", "ASR_INPUT_MODE"):
            self._post_ui(self._refresh_capture)
        else:
            self._post_ui(self.refresh)

    def _toggle_microphone(self) -> None:
        speech = services().get_optional(SpeechService)
        if speech is None:
            return
        capture = speech.capture_state()
        if capture.mode != "radio":
            return
        active = not (capture.active and capture.session_id == self._capture_session)
        self._capture_generation += 1
        self._capture_requested = speech.set_radio_capture(
            active=active, session_id=self._capture_session, generation=self._capture_generation,
        ) and active
        self._apply_capture_state(speech.capture_state())

    def _refresh_capture(self) -> None:
        if self.is_closed:
            return
        speech = services().get_optional(SpeechService)
        capture = speech.capture_state() if speech is not None else ASRCaptureState()
        if self._capture_requested and not desktop_hardcore_selected():
            if (capture.ready and capture.active and capture.permitted
                    and capture.mode == "radio" and capture.session_id == self._capture_session):
                self._capture_generation += 1
                self._capture_requested = speech.set_radio_capture(
                    active=True, session_id=self._capture_session, generation=self._capture_generation, renew=True,
                )
                capture = speech.capture_state()
            else:
                self._capture_requested = False
        if capture != self.state.capture:
            self._apply_capture_state(capture)

    def _apply_capture_state(self, capture: ASRCaptureState) -> None:
        self.update_state(capture=capture, capture_owned=capture.session_id == self._capture_session)

    def _on_capture_changed(self, event: Any) -> None:
        capture = getattr(event, "data", None)
        if isinstance(capture, ASRCaptureState):
            self._post_ui(lambda: self._apply_capture_state(capture))

    def close(self) -> None:
        if self.is_closed:
            return
        self._capture_timer.stop()
        speech = services().get_optional(SpeechService)
        if speech is not None:
            speech.release_radio_capture(self._capture_session)
        super().close()
