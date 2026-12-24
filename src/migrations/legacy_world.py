"""Project offline 0.1.1 character views to Timeline and portable character knowledge."""
from __future__ import annotations

import base64
from collections import Counter, defaultdict
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import re
from pathlib import Path
import sqlite3
from uuid import NAMESPACE_URL, uuid5

from domain.timeline import CausalLink, CausalRelation, EventKind
from domain.timeline.archive import validate_archive
from domain.timeline.assets import TimelineAsset
from infrastructure.timeline.assets import SQLiteTimelineAssets
from infrastructure.timeline.sqlite import SQLiteTimelineRepository
from services.conversation_timeline import ConversationTimeline, semantic_message
from services.timeline_runtime import SessionTimelineRuntime


class MigrationBlocked(ValueError):
    """Only fixed reason codes may cross the diagnostics boundary."""


def require(condition, reason):
    if not condition:
        raise MigrationBlocked(reason)


def _unique(items):
    result = dict(items)
    require(len(result) == len(items), "duplicate_json_field")
    return result


def decode(raw):
    def invalid(_):
        raise MigrationBlocked("invalid_json")

    try:
        return json.loads(raw, object_pairs_hook=_unique, parse_constant=invalid)
    except (TypeError, json.JSONDecodeError, UnicodeError):
        raise MigrationBlocked("invalid_json") from None


@dataclass
class Fact:
    message: dict
    actor: str
    turn: str | None
    witnesses: list[str]
    reply_to: str | None = None


@dataclass
class HistoryPlan:
    facts: dict[str, Fact]
    assets: dict[str, TimelineAsset]
    views: dict[str, list[tuple[str, str]]]
    counts: dict[str, int]


def _content(text, meta, assets, read_image):
    require(isinstance(text, str), "invalid_content")
    parts = meta.pop("multimodal_parts", [])
    multimodal = meta.pop("is_multimodal_list", False)
    require(type(multimodal) is bool and isinstance(parts, list), "invalid_parts")
    if not multimodal and not parts:
        return text
    content = [{"type": "text", "text": text}] if text else []
    for part in parts:
        require(isinstance(part, dict) and part.get("type") == "image_url"
                and set(part) <= {"type", "image_url", "display_role", "is_local_file"},
                "unsupported_attachment")
        ref = part.get("image_url")
        require(isinstance(ref, dict) and set(ref) == {"url"} and isinstance(ref["url"], str),
                "invalid_image_reference")
        asset = read_image(ref["url"])
        assets[asset.asset_id] = asset
        item = asset.reference()
        if "display_role" in part:
            require(part["display_role"] in ("assistant", "user"), "invalid_display_role")
            item["display_role"] = part["display_role"]
        content.append(item)
    return content


def legacy_image(name: str, data: bytes) -> TimelineAsset:
    """0.1.1 named files by the hash of the encoded image, not its raw bytes."""
    kind = {"png": "image/png", "jpg": "image/jpeg", "webp": "image/webp"}.get(name.split(".")[-1])
    require(kind and data and name.split(".")[0] == sha256(base64.b64encode(data)).hexdigest(),
            "image_checksum")
    return TimelineAsset.create(kind, data)


def _message(row, offset, assets, read_image):
    meta = decode(row["meta_data"]) if row["meta_data"] else {}
    require(isinstance(meta, dict), "invalid_metadata")
    content = _content(row["content"], meta, assets, lambda url: read_image(row["character_id"], url))
    require(not set(meta).intersection({"content", "message_id", "role", "time"}), "shadowed_message")
    for key in ("target", "event_type", "participants", "structured_data"):
        value = row[key]
        if value not in (None, ""):
            if key in ("participants", "structured_data"):
                value = decode(value)
                require(isinstance(value, list if key == "participants" else dict), "invalid_metadata")
            require(key not in meta or meta[key] == value, "conflicting_metadata")
            meta[key] = value
    require(semantic_message(meta) == meta, "unsupported_metadata")
    require(isinstance(row["timestamp"], str)
            and re.fullmatch(r"\d{4}-\d\d-\d\d[ T]\d\d:\d\d:\d\d(?:\.\d{1,6})?(?:Z|[+-]\d\d:\d\d)?",
                             row["timestamp"]), "invalid_timestamp")
    try:
        stamp = datetime.fromisoformat(row["timestamp"])
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=offset)
        instant = stamp.astimezone(timezone.utc).isoformat(timespec="microseconds")
    except (TypeError, ValueError, OverflowError):
        raise MigrationBlocked("invalid_timestamp") from None
    mid = row["message_id"]
    require(isinstance(mid, str) and mid and mid.strip() == mid, "missing_message_id")
    return dict(meta, message_id=mid, time=instant, content=content)


@contextmanager
def _offline_world(backup):
    require(backup.is_file() and not backup.is_symlink() and not any(
        backup.with_name(backup.name + suffix).exists() for suffix in ("-wal", "-shm", "-journal")),
        "standalone_backup_required")
    with closing(sqlite3.connect(backup.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA query_only=ON")
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
        require(not any(t.lower().startswith("timeline_") for t in tables), "existing_timeline")
        require({"history", "memories", "variables", "embeddings"} <= tables, "unknown_world_schema")
        require(db.execute("PRAGMA quick_check").fetchall() == [("ok",)]
                and not db.execute("PRAGMA foreign_key_check").fetchone(), "database_integrity")
        yield db, tables


def _legacy_graph(db, tables, owners):
    """Report source-only graph rows. A message reference is not a versioned memory ID."""
    names = {"graph_entities", "graph_relations", "graph_entity_aliases",
             "graph_entity_embeddings", "graph_processed_messages"}
    found = {name for name in tables if name.lower().startswith("graph_")}
    if not found:
        return {}
    require({"graph_entities", "graph_relations"} <= found <= names, "unknown_graph_schema")
    for table, required in (
        ("graph_entities", {"id", "character_id", "name"}),
        ("graph_relations", {"id", "character_id", "subject_id", "predicate", "object_id", "source_message_id"}),
    ):
        columns = {row[1]: row for row in db.execute(f"PRAGMA table_xinfo({table})")}
        require(required <= columns.keys() and columns["id"][2].upper() == "INTEGER"
                and columns["id"][5] == 1 and sum(row[5] != 0 for row in columns.values()) == 1,
                "unknown_graph_schema")
    counts = {name: db.execute(f"SELECT count(*) FROM {name}").fetchone()[0] for name in sorted(found)}
    for table in ("graph_entities", "graph_processed_messages"):
        if table in found:
            require(all(row[0] in owners for row in db.execute(
                f"SELECT DISTINCT character_id COLLATE BINARY FROM {table}")), "unknown_graph_owner")
    invalid, unsourced = db.execute("""
        SELECT count(*) FILTER (WHERE s.id IS NULL OR o.id IS NULL
                    OR r.character_id COLLATE BINARY IS NOT s.character_id
                    OR r.character_id COLLATE BINARY IS NOT o.character_id),
               count(*) FILTER (WHERE r.source_message_id IS NULL)
        FROM graph_relations r LEFT JOIN graph_entities s ON s.id=r.subject_id
                               LEFT JOIN graph_entities o ON o.id=r.object_id
    """).fetchone()
    require(not invalid, "invalid_graph_owner")
    counts["graph_without_message"] = unsourced
    counts["graph_with_message_reference"] = counts["graph_relations"] - unsourced
    return counts


def read_history(backup: Path, owners: set[str], utc_offset_minutes: int, read_image) -> HistoryPlan:
    """Read an offline SQLite snapshot. The caller owns isolation and attachment resolution."""
    require(type(utc_offset_minutes) is int and -720 <= utc_offset_minutes <= 840, "invalid_offset")
    offset = timezone(timedelta(minutes=utc_offset_minutes))
    facts, assets, views, turns = {}, {}, defaultdict(list), defaultdict(dict)
    counts = dict(rows=0, deleted=0, archived=0)
    with _offline_world(backup) as (db, tables):
        counts.update(_legacy_graph(db, tables, owners))
        for table in ("memories", "variables", "embeddings", "sentence_embeddings"):
            counts[table] = db.execute(f"SELECT count(*) FROM {table}").fetchone()[0] if table in tables else 0
        columns = {r[1] for r in db.execute("PRAGMA table_info(history)")}
        required = {"id", "character_id", "role", "timestamp", "is_active", "is_deleted", "speaker",
                    "sender", "message_id", "turn_id", "content", "target", "event_type",
                    "meta_data", "structured_data", "participants"}
        auxiliary = {"tags", "entities", "rag_id", "embedding", "req_id", "task_uid", "thinking",
                     "llm_prompt_tokens", "llm_completion_tokens", "llm_total_tokens", "llm_reasoning_tokens",
                     "llm_cached_prompt_tokens", "llm_cache_write_tokens", "llm_cost", "llm_cost_currency",
                     "llm_cost_source", "llm_model", "llm_provider"}
        require(required <= columns <= required | auxiliary, "unknown_history_schema")
        present = " OR ".join(f"({key} IS NOT NULL AND {key} NOT IN ('', '[]'))"
                              for key in sorted(columns & auxiliary))
        counts["auxiliary_rows"] = db.execute(
            f"SELECT count(*) FROM history WHERE is_deleted=0 AND ({present or '0'})"
        ).fetchone()[0]
        db.row_factory = sqlite3.Row
        for row in db.execute("SELECT " + ",".join(sorted(required)) + " FROM history ORDER BY id"):
            counts["rows"] += 1
            require(row["is_deleted"] in (0, 1) and row["is_active"] in (0, 1), "invalid_flags")
            if row["is_deleted"]:
                counts["deleted"] += 1
                continue
            counts["archived"] += int(not row["is_active"])
            owner = row["character_id"]
            actor = row["speaker"] or row["sender"]
            require(owner in owners and (actor == "Player" or actor in owners), "unbound_character")
            require(not row["sender"] or row["sender"] == actor, "conflicting_author")
            require(row["role"] == ("assistant" if actor == owner else "user"), "unsupported_role")
            message = _message(row, offset, assets, read_image)
            mid, turn = message["message_id"], row["turn_id"] or None
            fact = facts.setdefault(mid, Fact(message, actor, turn, []))
            require((fact.message, fact.actor, fact.turn) == (message, actor, turn), "conflicting_message")
            require(owner not in fact.witnesses, "duplicate_view")
            fact.witnesses.append(owner)
            views[owner].append((mid, row["role"]))
            if turn:
                require(isinstance(turn, str) and turn.startswith("turn:") and len(turn) > 5,
                        "invalid_turn")
                side = mid.partition(":")[0]
                require(side in ("in", "out") and mid.startswith(side + ":")
                        and turns[turn].setdefault(side, mid) == mid, "ambiguous_turn")
    require(facts, "empty_history")
    require(set(views) == owners, "binding_mismatch")
    for fact in facts.values():
        require(fact.actor == "Player" or fact.actor in fact.witnesses, "missing_author_view")
    for turn in turns.values():
        require("out" in turn, "incomplete_turn")
        reply = facts[turn["out"]]
        require(reply.actor != "Player", "invalid_responder")
        if "in" in turn:
            question = facts[turn["in"]]
            require(reply.actor in question.witnesses and question.message.get("target") == reply.actor,
                    "unwitnessed_reply")
            reply.reply_to = turn["in"]
    ordered = dict(sorted(facts.items(), key=lambda item: item[1].message["time"]))
    dispatched = set()
    for mid, fact in ordered.items():
        require(not fact.reply_to or fact.reply_to in dispatched, "out_of_order_reply")
        dispatched.add(mid)
    for owner, expected in views.items():
        require([mid for mid, fact in ordered.items() if owner in fact.witnesses]
                == [mid for mid, _ in expected], "inconsistent_order")
    counts.update(messages=len(facts), observers=len(views), attachments=len(assets),
                  attachment_bytes=sum(len(a.data) for a in assets.values()),
                  replies=sum(f.reply_to is not None for f in facts.values()),
                  disclosures=sum(len(f.witnesses) - 1 for f in facts.values()))
    return HistoryPlan(ordered, assets, dict(views), counts)


def build_timeline(plan: HistoryPlan, destination: Path, identity: str):
    """Use production Timeline writes in a fresh private staging directory."""
    with destination.open("xb"):
        pass
    repo = SQLiteTimelineRepository(destination)
    session, branch = "legacy-" + identity, "history-" + identity
    repo.create_session(session, branch)
    repo.select("desktop", branch, expected=None)
    store = SQLiteTimelineAssets(lambda: sqlite3.connect(destination))
    for asset in plan.assets.values():
        store.put(asset)
    conversation = ConversationTimeline(SessionTimelineRuntime(repo, repo), store)
    timeline = conversation.runtime.timeline
    events = {}
    for mid, fact in plan.facts.items():
        first = fact.witnesses[0] if fact.actor == "Player" else fact.actor
        links = ()
        if fact.reply_to:
            links = (CausalLink(CausalRelation.REPLY_TO, events[fact.reply_to]),)
        event = conversation.record_message(fact.message, [first], actor_id=fact.actor,
                                            player=fact.actor == "Player", links=links)
        events[mid] = event.event_id
        for owner in fact.witnesses:
            if owner != first:
                timeline.publish(EventKind.EVENT_OBSERVED, observers=[owner],
                                 links=(CausalLink(CausalRelation.OBSERVES, event.event_id),),
                                 key=f"legacy-observer:{event.event_id}:{owner}",
                                 occurred_at=fact.message["time"])
    reopened = SQLiteTimelineRepository(destination)
    restored = SessionTimelineRuntime(reopened, reopened).timeline
    for owner, expected in plan.views.items():
        actual = restored.messages(owner)
        require([(m["message_id"], m["role"]) for m in actual] == expected, "visibility_mismatch")
        for message in actual:
            source = plan.facts[message["message_id"]]
            require(message["speaker"] == source.actor and message["content"] == source.message["content"],
                    "message_mismatch")
    archive = reopened.export_session(session)
    validate_archive(archive)
    require(len(archive.events) == plan.counts["rows"] - plan.counts["deleted"]
            and {a.asset_id: a for a in archive.assets} == plan.assets, "archive_mismatch")
    for event in archive.events:
        if event.kind == EventKind.EVENT_OBSERVED:
            target = restored.event(event.links[0].event_id)
            require(target.occurred_at == event.occurred_at, "observation_time_mismatch")
        else:
            payload = event.payload.to_dict()
            original = plan.facts[payload["message_id"]].message
            require(event.occurred_at == original["time"] and payload["message"] == semantic_message(original),
                    "semantic_mismatch")
    return archive.to_document().to_dict()


def _compact(value, *, sort_keys=False):
    return json.dumps(value, sort_keys=sort_keys, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def _envelope(name, version, scope, owner, **payload):
    body = dict(format=name, version=version, scope=scope, source_character=owner, **payload)
    body["checksum_sha256"] = sha256(_compact(list(body.values())).encode()).hexdigest()
    return _compact(body)


def _memory(row, offset, profile):
    require(type(row["eternal_id"]) is int and row["eternal_id"] > 0 and row["id"] > 0,
            "invalid_memory_identity")
    require(row["is_deleted"] in (0, 1) and row["is_forgotten"] in (0, 1)
            and not (row["is_deleted"] and row["is_forgotten"]), "ambiguous_memory_state")
    require(all(row[k] in (None, "", "[]") for k in ("participants", "tags"))
            and row["embedding"] is None and row["embedding_id"] is None
            and not row.get("last_accessed"), "unmapped_memory_metadata")
    content = row["content"]
    priority = str(row["priority"]).lower()
    require(isinstance(content, str) and 0 < len(content.strip()) <= 2000, "invalid_memory_content")
    require(priority in {"low", "normal", "high", "critical"}, "unknown_priority")
    uid = uuid5(NAMESPACE_URL, _compact(["neuromita/0.1.1", profile, row["character_id"], row["eternal_id"]]))
    record = dict(id=str(uid), priority=priority, content=content)
    entities = decode(row["entities"]) if row.get("entities") else []
    require(isinstance(entities, list) and len(entities) <= 32
            and all(isinstance(s, str) and s.strip() and len(s) <= 200 for s in entities),
            "invalid_entities")
    if entities:
        record["entities"] = entities
    if row["type"] != "fact":
        island = str(row["type"]).removeprefix("island:")
        require(row["type"] == "island:" + island and island in {
            "relationship", "opinion", "preferences", "commitments_conflicts", "language"
        }, "unsupported_memory_kind")
        record["kind"] = {"island": island}
    if row["is_deleted"] or row["is_forgotten"]:
        record["state"] = "deleted" if row["is_deleted"] else "forgotten"
    created = None
    if row["date_created"]:
        for fmt in ("%d.%m.%Y %H:%M:%S", "%d.%m.%Y_%H.%M", "%d.%m.%Y %H:%M"):
            try:
                local = datetime.strptime(row["date_created"], fmt).replace(tzinfo=offset)
                created = local.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
                break
            except (TypeError, ValueError, OverflowError):
                continue
        require(created is not None, "invalid_memory_date")
    accesses = row.get("access_count", 0)
    require(type(accesses) is int and accesses >= 0, "invalid_access_count")
    record["origin"] = dict(created=created, row_id=row["id"], access_count=accesses)
    return record


def _variable(row, approved):
    key = row["key"]
    require(isinstance(key, str) and re.fullmatch(r"[a-zA-Z_][a-zA-Z_0-9]{0,79}", key),
            "invalid_variable_name")
    require(key not in {"CHARACTER_ID", "CURRENT_INPUT", "ACCEPTED_REPLIES", "attitude", "boredom", "stress"},
            "computed_variable")
    require(key in approved, "unclassified_variable")
    require(isinstance(row["value"], str), "invalid_variable_value")
    value = decode(row["value"])

    def validate(item):
        if isinstance(item, dict):
            for child in item.values():
                validate(child)
        elif isinstance(item, list):
            for child in item:
                validate(child)
        elif type(item) is int:
            require(-(2**63) <= item < 2**64, "integer_out_of_range")
        elif type(item) is float:
            raise MigrationBlocked("float_requires_review")

    validate(value)
    require(len(_compact(value).encode()) <= 4096, "oversized_variable")
    return json.loads(_compact(value, sort_keys=True))


@dataclass
class KnowledgePlan:
    archives: dict[str, str]
    report: dict


def read_knowledge(backup: Path, owners: set[str], fixture: dict) -> KnowledgePlan:
    """Independent, all-or-nothing portable knowledge preview for one synthetic profile."""
    minutes = fixture.get("utc_offset_minutes")
    require(type(minutes) is int and -720 <= minutes <= 840, "invalid_offset")
    offset = timezone(timedelta(minutes=minutes))
    profile = fixture.get("profile_id")
    require(isinstance(profile, str) and re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", profile), "missing_profile_id")
    approved = fixture.get("user_variables", {})
    require(isinstance(approved, dict) and set(approved) <= owners and all(
        isinstance(keys, list) and all(isinstance(k, str) for k in keys) and len(keys) == len(set(keys))
        for keys in approved.values()), "invalid_variable_selection")
    records, variables = defaultdict(list), defaultdict(dict)
    seen, unique = set(), set()
    issues, totals, accepted = Counter(), {}, {}
    states = Counter()
    with _offline_world(backup) as (db, tables):
        source_only = _legacy_graph(db, tables, owners)
        db.row_factory = sqlite3.Row
        for table, order in (("memories", "id"), ("variables", "character_id,key")):
            columns = {r[1] for r in db.execute(f"PRAGMA table_xinfo({table})")}
            if table == "memories":
                required = {"id", "character_id", "eternal_id", "priority", "content", "type", "date_created",
                            "is_deleted", "is_forgotten", "entities", "embedding_id", "embedding", "tags", "participants"}
                require(required <= columns <= required | {"access_count", "last_accessed"}, "unknown_memory_schema")
            else:
                require(columns == {"character_id", "key", "value"}, "unknown_variable_schema")
            totals[table] = db.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
            accepted[table] = 0
            for row in db.execute(f"SELECT * FROM {table} ORDER BY {order}"):
                owner = row["character_id"]
                try:
                    require(owner != "_system", "system_state")
                    require(owner in owners, "unbound_owner")
                    if table == "memories":
                        record = _memory(dict(row), offset, profile)
                        require(record["id"] not in seen, "duplicate_memory_id")
                        seen.add(record["id"])
                        if record.get("state") != "deleted":
                            key = (owner, row["type"], "" if "kind" in record else " ".join(record["content"].split()).lower())
                            require(key not in unique, "duplicate_memory_or_island")
                            unique.add(key)
                        records[owner].append(record)
                        states[record.get("state", "active")] += 1
                    else:
                        value = _variable(row, approved.get(owner, []))
                        require(row["key"] not in variables[owner], "duplicate_variable")
                        variables[owner][row["key"]] = value
                    accepted[table] += 1
                except MigrationBlocked as exc:
                    issues[f"{table}.{exc}"] += 1
    for table in totals:
        rejected = sum(n for reason, n in issues.items() if reason.startswith(table + "."))
        require(totals[table] == accepted[table] + rejected, "knowledge_count_mismatch")
    archives = {}
    for owner in sorted(set(records) | set(variables)):
        memory = _envelope("neuromita-retained-memory-records", 2, "retained_memory_records",
                           owner, records=records[owner])
        values = _envelope("neuromita-user-character-variables", 1, "user_variables_only",
                           owner, variables=dict(sorted(variables[owner].items())))
        bundle = _envelope("neuromita-character-knowledge", 1, "retained_memory_and_user_variables",
                           owner, memory_archive=memory, variables_archive=values)
        if (len(records[owner]) > 256 or len(variables[owner]) > 64 or len(memory.encode()) > 1_048_576
                or len(values.encode()) > 262_144 or len(bundle.encode()) > 1_376_256):
            issues["bundle_limit"] += 1
        archives[owner] = bundle
    report = dict(rows=totals, mapped=accepted, states=dict(states), blockers=dict(issues))
    if source_only:
        report["source_only"] = source_only
    return KnowledgePlan({} if issues else archives, report)
