#!/usr/bin/env python3
"""Export OpenCode sessions to Hugging Face Session Traces Format JSONL.

OpenCode's `opencode.db` has evolved across schemas:
- current v2 installs store sessions in `session_v2`, messages in
  `session_message`, and parts in `session_part` (or inline in
  `session_message.data.content`);
- older migrated databases also keep `session` / `message` / `part`, which hold
  file patches and older messages missing from the v2 tables.

The export reads whichever tables exist, taking the union of messages by id and
resolving parts in order: legacy `part`, `session_part`, then inline `content`.

Usage: export_opencode.py DB OUT_DIR
"""

import collections
import datetime
import json
import pathlib
import re
import sqlite3
import sys

STEP_MARKERS = ("step-start", "step-finish")


def dumps(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, default=str, separators=(",", ":"))


def slug(text: str | None, fallback: str = "untitled") -> str:
    return re.sub(r"[^A-Za-z0-9]+", "-", text or "").strip("-").lower()[:60] or fallback


def file_label(item: dict) -> str:
    url = item.get("url")
    if isinstance(url, str) and url.startswith("data:"):
        url = None
    return item.get("filename") or item.get("name") or url or item.get("mime") or ""


def blocks_text(blocks: list[dict] | None) -> str:
    """Tool output is a list of content blocks: keep text, stand in for files."""
    out = []
    for b in blocks or []:
        if b.get("type") == "text":
            out.append(b.get("text", ""))
        else:
            out.append(f"[{b.get('type')}: {file_label(b)}]")
    return "\n".join(out)


def chat_messages(role: str, parts: list[dict]) -> list[dict]:
    """Split one OpenCode chat message into STS messages, keeping part order.

    Text and reasoning stay on the message itself. Every tool call is announced
    on it and answered by a `tool` message; text that follows a call starts a
    new message so nothing is reordered.
    """
    out: list[dict] = []
    text: list[str] = []
    reasoning: list[str] = []
    calls: list[tuple[dict, str]] = []

    def flush() -> None:
        nonlocal text, reasoning, calls
        if text or reasoning or calls:
            message = {"role": role, "content": "\n".join(text)}
            if reasoning:
                message["reasoningContent"] = "\n".join(reasoning)
            if calls:
                message["toolCalls"] = [call for call, _ in calls]
            out.append(message)
            out.extend({"role": "tool", "toolCallId": call["id"], "content": result} for call, result in calls)
        text, reasoning, calls = [], [], []

    for part in parts:
        kind = part.get("type")
        if kind in ("text", "reasoning", "file", "compaction") and calls:
            flush()
        if kind == "text":
            text.append(part.get("text") or "")
        elif kind == "reasoning":
            reasoning.append(part.get("text") or "")
        elif kind == "tool":
            state = part.get("state") or {}
            call = {
                "id": part.get("callID") or part.get("id") or f"call_{len(out) + len(calls)}",
                "function": {
                    "name": part.get("tool") or part.get("name") or "tool",
                    "arguments": dumps(state.get("input") or {}),
                },
            }
            # older rows keep the output in `state.output`, newer ones in `state.content` blocks
            result = state.get("output") if isinstance(state.get("output"), str) else blocks_text(state.get("content"))
            if state.get("error") is not None:
                result = f"{result}\n[error] {dumps(state['error'])}".strip()
            calls.append((call, result))
        elif kind == "patch":
            # `files` is a dict keyed by path in newer versions and a list in older ones.
            # A patch has no call id, so it is identified by its own row id.
            files = dumps(part.get("files") or {})
            calls.append(({"id": part.get("id") or part["_partId"], "function": {"name": "patch", "arguments": files}}, "applied"))
        elif kind == "file":
            text.append(f"[file: {file_label(part)}]")
        elif kind == "compaction":
            text.append(part.get("summary") or "")
        elif kind not in STEP_MARKERS:
            text.append(f"[{kind}] {dumps(part)}")
    flush()
    return out


def session_items(db: sqlite3.Connection, session_id: str, tables: set[str]) -> list[tuple]:
    """Every message of a session as (created, id, type, data, parts), oldest first."""
    v2 = (
        db.execute(
            "select id, type, time_created, data from session_message where session_id=? and type<>'idle' order by time_created, seq",
            (session_id,),
        ).fetchall()
        if "session_message" in tables
        else []
    )
    parts: dict[str, list[dict]] = collections.defaultdict(list)
    if "part" in tables:
        for message_id, part_id, data in db.execute(
            "select message_id, id, data from part where session_id=? order by message_id, time_created, id", (session_id,)
        ):
            part = json.loads(data)
            part["_partId"] = part_id
            if part.get("type") not in STEP_MARKERS:
                parts[message_id].append(part)

    session_parts: dict[str, list[dict]] = collections.defaultdict(list)
    if "session_part" in tables:
        for message_id, ordinal, data in db.execute(
            "select message_id, ordinal, data from session_part where session_id=? order by message_id, ordinal",
            (session_id,),
        ):
            part = json.loads(data)
            part["_partId"] = f"{message_id}:{ordinal}"
            if part.get("type") not in STEP_MARKERS:
                session_parts[message_id].append(part)

    items = []
    seen = set()
    for message_id, kind, created, data in v2:
        parsed = json.loads(data)
        msg_parts = parts.get(message_id) or session_parts.get(message_id) or parsed.get("content") or []
        items.append((created, message_id, kind, parsed, msg_parts))
        seen.add(message_id)
    if "message" in tables:
        for message_id, created, data in db.execute(
            "select id, time_created, data from message where session_id=? order by time_created, id", (session_id,)
        ):
            if message_id not in seen:
                parsed = json.loads(data)
                items.append((created, message_id, parsed.get("role"), parsed, parts.get(message_id, [])))
    return sorted(items, key=lambda item: (item[0], item[1]))


def to_sts(kind: str, data: dict, parts: list[dict]) -> list[dict]:
    """One OpenCode message of any type as STS messages."""
    stamp = (data.get("time") or {}).get("created") or 0
    model = data.get("model")
    if isinstance(model, dict):
        model = "/".join(filter(None, (model.get("providerID"), model.get("modelID") or model.get("id"))))
    else:
        model = "/".join(filter(None, (data.get("providerID"), data.get("modelID"))))

    if kind == "user" and not parts:
        text = data.get("text") or ""
        for f in data.get("files") or []:
            text += f"\n[file: {file_label(f)}]"
        messages = [{"role": "user", "content": text}]
    elif kind in ("user", "assistant"):
        messages = chat_messages(kind, parts)
    elif kind == "synthetic":
        messages = [{"role": "user", "content": data.get("text") or ""}]
    elif kind in ("compaction", "system"):
        messages = [{"role": "system", "content": data.get("summary") or data.get("text") or data.get("description") or ""}]
    else:
        messages = [{"role": "system", "content": dumps({k: v for k, v in data.items() if k not in ("time", "metadata")})}]

    for message in messages:
        message["timestamp"] = stamp
        if message["role"] == "assistant" and model:
            message["model"] = model
    return messages


def disambiguate_call_ids(messages: list[dict]) -> None:
    """Some providers reuse a call id later in a session; number the repeats so each result finds its call."""
    occurrences: collections.Counter = collections.Counter()
    latest: dict[str, str] = {}
    for message in messages:
        for call in message.get("toolCalls", ()):
            occurrences[call["id"]] += 1
            renamed = call["id"] + (f"#{occurrences[call['id']]}" if occurrences[call["id"]] > 1 else "")
            latest[call["id"]] = renamed
            call["id"] = renamed
        if message["role"] == "tool":
            message["toolCallId"] = latest.get(message["toolCallId"], message["toolCallId"])


def main() -> None:
    if len(sys.argv) != 3 or sys.argv[1] in ("-h", "--help"):
        is_help = len(sys.argv) > 1 and sys.argv[1] in ("-h", "--help")
        print(__doc__.strip(), file=sys.stdout if is_help else sys.stderr)
        sys.exit(0 if is_help else 2)
    db = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True)
    out_dir = pathlib.Path(sys.argv[2])
    tables = {row[0] for row in db.execute("select name from sqlite_master where type='table'")}

    sessions = {}
    if "session_v2" in tables:
        sessions = {row[0]: row for row in db.execute("select id, parent_id, directory, title, time_created from session_v2")}
    if "session" in tables:
        for row in db.execute("select id, parent_id, directory, title, time_created from session"):
            sessions.setdefault(row[0], row)

    stats: collections.Counter = collections.Counter()
    for session_id, parent, directory, title, created in sessions.values():
        items = session_items(db, session_id, tables)
        if not items:
            stats["empty sessions"] += 1
            continue
        messages = [message for _, _, kind, data, parts in items for message in to_sts(kind, data, parts)]
        disambiguate_call_ids(messages)
        if not title:
            title = next((m["content"].splitlines()[0][:80] for m in messages if m["role"] == "user" and m["content"]), "untitled")

        day = datetime.datetime.fromtimestamp((created or items[0][0]) / 1000)
        path = out_dir / "opencode" / f"{day:%Y}" / f"{day:%m}" / f"{day:%Y-%m-%d}_{slug(title)}_{session_id}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        header = {"type": "session", "harness": "opencode", "id": session_id, "name": title, "directory": directory, "parent": parent}
        with path.open("w", encoding="utf-8") as f:
            f.write(dumps(header) + "\n")
            for message in messages:
                f.write(dumps({"type": "message", "message": message}) + "\n")

        stats["sessions"] += 1
        stats["messages"] += len(messages)
        stats["tool calls"] += sum(len(m.get("toolCalls", ())) for m in messages)
        stats["bytes"] += path.stat().st_size

    print(f"sessions={stats['sessions']} (empty skipped: {stats['empty sessions']}) messages={stats['messages']} "
          f"tool calls={stats['tool calls']} size={stats['bytes'] / 1048576:.1f} MB")


if __name__ == "__main__":
    main()
