#!/usr/bin/env python3
"""Export Antigravity conversations to Hugging Face Session Traces Format JSONL.

Antigravity writes a readable transcript next to each conversation, at
brain/<id>/.system_generated/logs/transcript_full.jsonl (transcript.jsonl is a
truncated fallback). Conversations without one exist only as protobuf and are
skipped and counted.

Usage: export_antigravity.py OUT_DIR NAME=ROOT[:TITLES_DB] ...
  NAME      label for the store; used as the output subfolder
  ROOT      a store root, i.e. the folder that holds `brain/`
  TITLES_DB optional conversation_summaries.db, to name conversations

Example:
  export_antigravity.py out cli=$HOME/.gemini/antigravity-cli:$HOME/.gemini/antigravity-cli/conversation_summaries.db
"""

import collections
import datetime
import json
import pathlib
import re
import sqlite3
import sys

BRAIN_ID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


def dumps(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, default=str, separators=(",", ":"))


def slug(text: str | None, fallback: str = "untitled") -> str:
    return re.sub(r"[^A-Za-z0-9]+", "-", text or "").strip("-").lower()[:60] or fallback


def epoch_ms(iso: str | None) -> int:
    return int(datetime.datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp() * 1000) if iso else 0


def transcript(brain: pathlib.Path) -> pathlib.Path | None:
    logs = brain / ".system_generated" / "logs"
    for name in ("transcript_full.jsonl", "transcript.jsonl"):
        if (logs / name).exists():
            return logs / name
    return None


def load_titles(db_path: str) -> dict[str, str]:
    if not db_path:
        return {}
    db = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    return dict(db.execute("select conversation_id, title from conversation_summaries"))


def convert(records: list[dict]) -> list[dict]:
    """Map transcript records to STS messages.

    A PLANNER_RESPONSE is one assistant turn, and the MODEL-sourced records
    after it are its tool results. Antigravity stores no call id, so a result
    goes to the first unanswered call with the same name, else the first
    unanswered one, else the call whose last result was still RUNNING. Records
    from SYSTEM become system messages.
    """
    messages: list[dict] = []
    calls: list[dict] = []  # the current turn's calls: id, name, result index, running

    def answer(kind: str, content: str, stamp: int, status: str) -> None:
        open_ = [i for i, c in enumerate(calls) if c["result"] is None]
        i = next((k for k in open_ if calls[k]["name"] == kind.lower()), None)
        i = i if i is not None else next(iter(open_), None)
        if i is not None:
            calls[i]["result"] = len(messages)
        else:
            i = next((k for k, c in enumerate(calls) if c["running"]), len(calls) - 1)
            if i < 0:
                i = None
        if i is None:
            messages.append({"role": "tool", "toolCallId": f"orphan-{len(messages)}", "content": content, "timestamp": stamp})
            return
        if calls[i]["running"]:  # a later result for the same call replaces its RUNNING snapshot
            messages[calls[i]["result"]]["content"] = content
        else:
            messages.append({"role": "tool", "toolCallId": calls[i]["id"], "content": content, "timestamp": stamp})
            calls[i]["result"] = len(messages) - 1
        calls[i]["running"] = status == "RUNNING"

    for n, record in enumerate(records):
        kind = record.get("type")
        content = record.get("content") or ""
        stamp = epoch_ms(record.get("created_at"))
        if kind == "PLANNER_RESPONSE":
            calls = []
            message = {"role": "assistant", "content": content, "timestamp": stamp}
            if record.get("thinking"):
                message["reasoningContent"] = record["thinking"]
            if record.get("model"):
                message["model"] = record["model"]
            for i, call in enumerate(record.get("tool_calls") or []):
                call_id = f"call-{n}-{i}"
                calls.append({"id": call_id, "name": (call.get("name") or "").lower(), "result": None, "running": False})
                message.setdefault("toolCalls", []).append(
                    {"id": call_id, "function": {"name": call.get("name") or "tool", "arguments": dumps(call.get("args") or {})}}
                )
            messages.append(message)
        elif kind == "USER_INPUT":
            calls = []
            messages.append({"role": "user", "content": content, "timestamp": stamp})
        elif record.get("source") == "MODEL":
            answer(kind, content, stamp, record.get("status"))
        else:
            messages.append({"role": "system", "content": f"[{kind}] {content}" if content else "", "timestamp": stamp})
    return messages


def export_store(out_dir: pathlib.Path, name: str, root: pathlib.Path, titles: dict[str, str]) -> collections.Counter:
    stats: collections.Counter = collections.Counter()
    for brain in sorted((root / "brain").iterdir()):
        if not BRAIN_ID.match(brain.name):
            continue
        path = transcript(brain)
        if path is None:
            stats["skipped, no transcript"] += 1
            continue
        records = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
        messages = convert(records)
        title = titles.get(brain.name) or next(
            (m["content"].splitlines()[0][:80] for m in messages if m["role"] == "user" and m["content"]), "untitled"
        )
        day = datetime.datetime.fromtimestamp(messages[0]["timestamp"] / 1000) if messages else datetime.datetime.now()
        out = out_dir / "antigravity" / name / f"{day:%Y-%m-%d}_{slug(title)}_{brain.name}.jsonl"
        out.parent.mkdir(parents=True, exist_ok=True)
        header = {"type": "session", "harness": "antigravity", "id": brain.name, "name": title, "store": name}
        with out.open("w", encoding="utf-8") as f:
            f.write(dumps(header) + "\n")
            for message in messages:
                f.write(dumps({"type": "message", "message": message}) + "\n")

        stats["conversations"] += 1
        stats["messages"] += len(messages)
        stats["tool calls"] += sum(len(m.get("toolCalls", ())) for m in messages)
        stats["bytes"] += out.stat().st_size
    return stats


def main() -> None:
    if len(sys.argv) < 3 or sys.argv[1] in ("-h", "--help"):
        is_help = len(sys.argv) > 1 and sys.argv[1] in ("-h", "--help")
        print(__doc__.strip(), file=sys.stdout if is_help else sys.stderr)
        sys.exit(0 if is_help else 2)
    out_dir = pathlib.Path(sys.argv[1])
    for spec in sys.argv[2:]:
        name, _, rest = spec.partition("=")
        root, _, titles_db = rest.partition(":")
        stats = export_store(out_dir, name, pathlib.Path(root).expanduser(), load_titles(titles_db))
        print(f"{name}: conversations={stats['conversations']} (no transcript, skipped: {stats['skipped, no transcript']}) "
              f"messages={stats['messages']} tool calls={stats['tool calls']} size={stats['bytes'] / 1048576:.1f} MB")


if __name__ == "__main__":
    main()
