from __future__ import annotations

import json
import os
from pathlib import Path
from threading import RLock
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import test_session_state_participants as fixtures

from controllers.model_controller import ModelController
from core.services import services
from domain.timeline.errors import InvalidTimelineOperation, TimelineError
from handlers.llm_providers.base import LLMResponse
from infrastructure.timeline.unity_sessions import SQLiteUnitySessions
from managers.character_manager import CharacterManager
from managers.conversation_event_writer import ConversationEventWriter
from managers.rag.rag_manager import RAGManager
from services.character_registry import ManagedCharacterRegistry
from services.contracts import CharacterRegistry, ChatGenerationRequest, GameLinkService, PromptBuilderService, SettingsService
from services.game_link_service import DisconnectedGameLinkService
from services.conversation_timeline import ConversationTimeline
from services.unity_sessions import UnitySessions


class HardcoreModelScopeTests(unittest.TestCase):
    def register(self, key, value):
        prior = services().get_optional(key)
        services().register(key, value, replace=True)
        def restore():
            services().unregister(key)
            if prior is not None:
                services().register(key, prior)
        self.addCleanup(restore)

    def setUp(self):
        fixture = fixtures.StateParticipantTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.f = fixture
        root = Path(fixture.temp.name)
        for template in ("Crazy", "Kind"):
            prompts = root / "Prompts" / template / "Default"
            prompts.mkdir(parents=True)
            (prompts / "main_template.txt").write_text("Authored language and role", encoding="utf-8")
        env = patch.dict(os.environ, {"NEUROMITA_PROMPTS_DIR": str(root / "Prompts")})
        env.start()
        self.addCleanup(env.stop)
        self.settings = Mock(spec=SettingsService)
        values = {
            "RAG_ENABLED": True, "RAG_SIM_THRESHOLD": 0.0, "RAG_VECTOR_SEARCH_ENABLED": False,
            "RAG_CROSS_ENCODER_ENABLED": False, "RAG_SEARCH_GRAPH": False, "RAG_CONTINUITY_ENABLED": False,
            "RAG_KEYWORD_SEARCH": True, "RAG_USE_FTS": True,
        }
        self.settings.get.side_effect = lambda name, default=None: values.get(name, default)
        self.register(SettingsService, self.settings)
        self.register(ConversationTimeline, fixture.conversation)
        get_settings = patch("managers.rag.rag_manager.SettingsManager.get", side_effect=self.settings.get.side_effect)
        get_settings.start()
        self.addCleanup(get_settings.stop)
        rag_instances = patch.object(RAGManager, "_INSTANCES", {})
        rag_instances.start()
        self.addCleanup(rag_instances.stop)

        self.manager = CharacterManager(initial_character_id="Crazy", resources=fixture.resources)
        self.registry = ManagedCharacterRegistry(self.manager)
        self.register(CharacterRegistry, self.registry)
        fixture.manager.get_all_characters = lambda: ["A", "B", "Kind"]
        fixture.resources.register_character("Kind", "Kind Mita")
        fixture.resources.memory_for("Kind").rag = None
        fixture.resources.memory_for("Kind").add_memory("nectarine code from Sandbox")
        self.sandbox = fixture.runtime.timeline.branch
        self.sessions = UnitySessions(fixture.coordinator, SQLiteUnitySessions(fixture.database.get_connection))
        self.register(UnitySessions, self.sessions)
        self.register(GameLinkService, DisconnectedGameLinkService())
        self.transition("into-hc", "hardcore_new", initial_world=(
            {"snapshot_id": "initial-world", "sha256": "b" * 64, "version": 1, "scene": "KindHouse"}))
        branch = self.f.runtime.timeline.branch
        self.a = self.sessions.bind_actor_memory(branch.session_id, branch.branch_id, "body_a", "Kind")
        self.b = self.sessions.bind_actor_memory(branch.session_id, branch.branch_id, "body_b", "Kind")
        for scope, text in ((self.a, "nectarine code unique Alpha"), (self.b, "nectarine code unique Bravo")):
            actor = self.manager.get_exact_actor(scope, self.sessions)
            actor.memory_system.rag = None
            actor.memory_system.add_memory(text)

        controller = object.__new__(ModelController)
        self.controller = controller
        controller.settings = self.settings
        controller.event_bus = Mock()
        controller.event_writer = ConversationEventWriter(self.registry.get, fixture.conversation)
        controller.preset_resolver = SimpleNamespace(resolve=lambda _: SimpleNamespace(capabilities={}, dialect_id=""))
        controller._resolve_preset_id = Mock(return_value=4)
        controller.model_pricing_manager = SimpleNamespace(resolve_for_preset=lambda _: None)
        controller._temporary_system_infos_lock = RLock()
        controller._temporary_system_infos = {}
        controller.model = SimpleNamespace(generate=Mock(return_value=LLMResponse(text="Hi<cmd> <light:on>.")))
        controller._store_last_usage = Mock()
        self.prompt_calls = []
        def build_prompt(request):
            # Keep the actual exact timeline and RAG lookup; present a minimal
            # authored prompt so no provider/global app services are necessary.
            memory = request.character.history_manager.load_history()
            content = json.dumps(memory, ensure_ascii=False) + str(request.rag_context)
            self.prompt_calls.append(content)
            return SimpleNamespace(messages=[{"role": "system", "content": content}], support_intents=False)
        builder = Mock(spec=PromptBuilderService); builder.build.side_effect = build_prompt
        self.register(PromptBuilderService, builder)

    def transition(self, identity, kind, **kwargs):
        self.sessions.handle(dict(protocol_version=1, command="prepare", kind=kind, operation_id=identity,
            expected_branch_id=self.f.runtime.selection.branch_id,
            snapshot={"snapshot_id": identity, "sha256": "a" * 64, "version": 1, "scene": "KindHouse"}, **kwargs))
        self.sessions.handle(dict(protocol_version=1, command="commit", operation_id=identity))
        self.sessions.handle(dict(protocol_version=1, command="ack", operation_id=identity))

    def turn(self, scope, suffix):
        return self.controller.generate_chat(ChatGenerationRequest(character_id=scope.owner_id,
            hardcore_actor_memory=scope.to_wire(), user_input="tell me the nectarine code", req_id=suffix,
            participants=["Kind"], task_uid=f"task-{suffix}"))

    def test_scoped_model_reads_rag_and_turns_and_never_uses_canonical_kind(self):
        self.assertIn("Hi", self.turn(self.a, "left-1").text)
        self.assertNotIn("<", self.turn(self.a, "left-2").text)
        self.assertIn("unique Alpha", self.prompt_calls[0])
        self.assertNotIn("unique Bravo", self.prompt_calls[0])
        self.assertNotIn("from Sandbox", self.prompt_calls[0])
        self.assertIn("left-1", self.prompt_calls[1])
        self.assertTrue(all(call.args[-1] == "Kind" for call in self.controller._resolve_preset_id.call_args_list))
        self.turn(self.b, "right-1")
        self.assertIn("unique Bravo", self.prompt_calls[-1])
        self.assertNotIn("left-1", self.prompt_calls[-1])
        self.assertFalse(self.f.runtime.timeline.messages("Kind"))
        self.transition("back-sandbox", "resume", target_branch_id=self.sandbox.branch_id)
        scope = self.f.resources.memory_for("Kind")
        self.assertEqual(scope.get_memory_content(1), "nectarine code from Sandbox")

    def test_reset_while_provider_returns_rejects_late_reply(self):
        def generate(*args, **kwargs):
            self.sessions.reset_actor_memory(self.a.session_id, self.a.branch_id, self.a.actor_id, "death-a")
            return LLMResponse(text="STALE SHOULD NOT RETURN OR WRITE")
        self.controller.model.generate.side_effect = generate
        try:
            result = self.turn(self.a, "delayed")
        except TimelineError:
            result = None
        self.assertIsNone(result)
        new_a = self.sessions.bind_actor_memory(self.a.session_id, self.a.branch_id, self.a.actor_id, "Kind")
        self.assertFalse(self.f.runtime.timeline.messages(new_a.owner_id))
        self.assertFalse(any("STALE SHOULD NOT" in str(row) for row in self.f.runtime.timeline.events()))
        self.assertNotEqual(new_a.owner_id, self.a.owner_id)
        self.controller.model.generate.side_effect = None
        self.turn(new_a, "fresh")
        self.assertNotIn("unique Alpha", self.prompt_calls[-1])
        self.assertNotIn("delayed", self.prompt_calls[-1])
        self.turn(self.b, "survivor")
        self.assertIn("unique Bravo", self.prompt_calls[-1])
        with self.assertRaises(InvalidTimelineOperation):
            self.controller.generate_chat(ChatGenerationRequest(character_id="Kind", user_input="bypass"))

    def test_desktop_overlay_uses_selected_history_and_voice_after_return_to_sandbox(self):
        from game_connections.desktop_session import DesktopSession, DesktopTurn
        self.transition("back-sandbox", "resume", target_branch_id=self.sandbox.branch_id)
        self.controller._get_game_state_for_character = Mock(side_effect=AssertionError("ambient world"))
        self.controller._context_snapshot_lock = RLock()
        self.controller._context_snapshot_cache = {}
        self.controller.model.generate.return_value = LLMResponse(text='Overlay answer<StartGame id="chess"/>')
        overlay = DesktopSession("overlay", "Kind")
        self.f.conversation.record_message(
            {"message_id": "foreign", "content": "private Crazy line"}, ("Crazy",),
            actor_id="Player", player=True)
        for text in ("selected Kind line", ""):
            turn = DesktopTurn.capture(self.sessions, overlay.character, "r1")
            request = ChatGenerationRequest(
                character_id=overlay.character, user_input=text, participants=["Player", overlay.character],
                task_uid="task-" + turn.history_id, req_id=turn.history_id, game_state=overlay.turn_state(),
                timeline_turn=turn.timeline, timeline_initiate=not text)
            response = self.controller.generate_chat(request)
            self.assertEqual(response.text, "Overlay answer")
            self.assertEqual(response.character_id, "Kind")
            self.assertEqual(response.voice_profile["character_id"], "Kind")
            self.assertEqual(self.controller._resolve_preset_id.call_args.args[-1], "Kind")
            self.assertNotIn("private Crazy line", self.prompt_calls[-1])
            self.assertNotIn("unique Alpha", self.prompt_calls[-1])
        self.assertIn("selected Kind line", self.prompt_calls[-1])
        self.assertEqual(self.registry.current_id(), "Crazy")
        self.assertFalse(any("Overlay answer" in str(row) for row in self.f.runtime.timeline.messages("Crazy")))

    def test_desktop_structured_reply_preserves_selected_visuals_without_game_actions(self):
        from game_connections.desktop_session import DesktopSession, DesktopTurn
        self.transition("back-sandbox", "resume", target_branch_id=self.sandbox.branch_id)
        self.controller._context_snapshot_lock = RLock()
        self.controller._context_snapshot_cache = {}
        self.controller.preset_resolver.resolve = lambda _: SimpleNamespace(
            capabilities={"structured_output": True}, dialect_id="")
        self.controller.model.generate.return_value = LLMResponse(text=json.dumps({
            "segments": [{"text": "Hi", "emotions": ["happy"], "commands": ["eye:heart", "light:on"],
                          "animations": ["wave"], "start_game": "chess", "target": "Kind"}],
        }))
        overlay = DesktopSession("overlay", "Crazy")
        turn = DesktopTurn.capture(self.sessions, overlay.character, "r1")
        response = self.controller.generate_chat(ChatGenerationRequest(
            character_id=overlay.character, user_input="Hello", participants=["Player", overlay.character],
            task_uid="task-" + turn.history_id, req_id=turn.history_id, game_state=overlay.turn_state(),
            timeline_turn=turn.timeline))
        self.assertEqual(response.character_id, "Crazy")
        self.assertEqual(response.voice_profile["character_id"], "Crazy")
        self.assertEqual(response.text, "Hi")
        segment = response.structured["segments"][0]
        self.assertEqual(segment["emotions"], ["happy"])
        self.assertEqual(segment["commands"], ["eye:heart"])
        self.assertEqual(segment["animations"], ["wave"])
        self.assertFalse(segment.get("start_game"))
        self.assertFalse(segment.get("target"))

    def test_scoped_desktop_reuses_normal_model_and_history_without_game_effects(self):
        guard = self.sessions.desktop_sandbox_scope("Kind")
        hc = self.f.runtime.timeline.branch
        self.f.conversation.record_message(
            {"message_id": "hc-sealed", "content": "private Hardcore side"}, ("Kind",),
            actor_id="Player", player=True)
        with self.f.conversation.use_runtime(self.sessions.desktop_sandbox_runtime(guard)):
            self.f.conversation.record_message(
                {"message_id": "desktop-prior", "content": "ordinary Sandbox side"}, ("Kind",),
                actor_id="Player", player=True)
        request = ChatGenerationRequest(character_id="Kind", desktop_sandbox_scope=guard,
                                        user_input="use my normal settings", req_id="desktop-real")
        self.controller._get_game_state_for_character = Mock(side_effect=AssertionError("ambient world"))
        with patch.object(self.controller, "process_rag", side_effect=AssertionError("ambient memory")), patch.object(
                self.controller.event_writer, "_fanout_turn", side_effect=AssertionError("ambient cache side effects")):
            response = self.controller.generate_chat(request)
        self.assertEqual(response.text, "Hi .")
        self.assertIn("ordinary Sandbox side", self.prompt_calls[-1])
        self.assertNotIn("private Hardcore side", self.prompt_calls[-1])
        self.assertEqual(self.controller._resolve_preset_id.call_args.args[-1], "Kind")
        self.assertEqual(self.controller.model.generate.call_args.kwargs["preset_id"], 4)
        self.assertIsNone(response.voice_profile)
        self.assertFalse(self.controller.model.generate.call_args.kwargs["capabilities_override"]["structured_output"])
        self.assertFalse(self.controller.model.generate.call_args.kwargs["capabilities_override"]["action_memory"])
        self.assertEqual(self.f.runtime.selection.branch_id, hc.branch_id)
        self.assertTrue(any("ordinary Sandbox side" in str(row) and "desktop-prior" in str(row)
                            for row in self.f.runtime.repository.read(guard.branch_id)))
        self.assertFalse(any("use my normal settings" in str(row) for row in self.f.runtime.timeline.events()))
