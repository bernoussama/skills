# Reference

## Sources

| Folder | On this machine | Collected by |
|---|---|---|
| `claude-code` | `~/.claude/projects` | copying `*.jsonl` |
| `codex`, `codex-archive` | `~/.codex/sessions`, `~/.codex/archived_sessions` | copying `*.jsonl`, decompressing `*.jsonl.zst` |
| `droid` | `~/.factory/sessions` | copying `*.jsonl` |
| `pi` | `~/.pi/agent/sessions` | copying `*.jsonl` |
| `opencode` | `~/.local/share/opencode/opencode.db` | `export_opencode.py` |
| `antigravity` | `~/.gemini/antigravity`, `~/.gemini/antigravity-cli`, `~/.gemini/antigravity-acp`, `~/.t3/userdata/providers/antigravity/*/antigravity-acp` | `export_antigravity.py`, into `app/`, `cli/`, `acp/`, `t3/` |
| `hermes` | its own session store | `hermes sessions export --format trace`, one file per session |

Only `.jsonl` is uploaded. Screenshots, memory files and indexes that agents keep
next to their sessions are left out.

T3 Code has no session files of its own: it runs Claude Code or Codex, and those
sessions are in `claude-code` and `codex`. ZCode sessions are not collected.

## What each converter relies on

**OpenCode** stores sessions in `opencode.db`. Current v2 databases use
`session_v2` / `session_message` / `session_part` (with some messages keeping
parts inline in `session_message.data.content`). Older migrated databases also
have `session` / `message` / `part`, which retain file patches and older
messages missing from the v2 tables. The converter reads whichever tables exist,
takes the union by message id, and resolves parts from legacy `part`, then
`session_part`, then inline `content`. Tool output is in `state.output` in older
rows and in `state.content` in newer ones. The old JSON `storage/` folder was
migrated into the database and is ignored.

**Antigravity** writes a readable transcript next to a conversation, at
`brain/<id>/.system_generated/logs/transcript_full.jsonl` (`transcript.jsonl`
is a truncated fallback). A `PLANNER_RESPONSE` record is one assistant turn;
the `MODEL`-sourced records after it are its tool results, matched to the calls
by name and then by order. Conversations without a transcript exist only as
protobuf: the `.pb` files from the IDE era are an opaque container, not raw
protobuf. `~/.gemini/antigravity-ide` and `~/.gemini/antigravity-backup` are
stale copies of other stores.

**Codex** compresses older sessions into `.jsonl.zst`. The bucket holds plain
`.jsonl` only.

**Hermes** redacts what it exports and stamps every line with a new timestamp
and new ids, so two exports of one session never compare equal. `sync_traces.py`
compares Hermes sessions with those fields ignored.

The OpenCode and Antigravity converters add a folder of their own inside the
output folder (`out/opencode/…`). `sync_traces.py` stages from that folder, and
refuses to upload when a staged folder holds a folder of its own name, which is
how a wrong path once put a second copy of `opencode` and `antigravity` into the
bucket. It reports the same shape in the bucket as an error.

## Session traces format

A converted session is a `.jsonl` whose first line is a header and whose other
lines are messages:

```json
{"type":"session","harness":"opencode","id":"ses_…","name":"Title"}
{"type":"message","message":{"role":"user","content":"…","timestamp":1760000000000}}
{"type":"message","message":{"role":"assistant","content":"…","reasoningContent":"…","toolCalls":[{"id":"c1","function":{"name":"read","arguments":"{\"path\":\"x\"}"}}],"model":"provider/model"}}
{"type":"message","message":{"role":"tool","toolCallId":"c1","content":"…"}}
```

- Roles are `user`, `assistant`, `system` and `tool`.
- `toolCalls[].function.arguments` is a JSON string. Every call needs a result
  whose `toolCallId` is the call's `id`, and ids must be unique in a session.
- Extra fields on the header are ignored. The converters add `directory` or
  `store` there.
- A call id must not be reused: some providers repeat one later in a session,
  so `export_opencode.py` numbers the repeats.
- Files are named `<date>_<title-slug>_<id>.jsonl`.

The Hub renders a custom `harness` value; `opencode` and `antigravity` were
confirmed to render. Docs: https://huggingface.co/docs/hub/agent-traces and
https://huggingface.co/docs/hub/session-traces-format.

## Redaction

`redact.py` replaces:

- key formats: `sk-…`, `sk-ant-…`, `sk-or-v1-…`, `hf_…`, GitHub, AWS access key
  ids, Google `AIza…`, Slack, Stripe, Groq, Telegram bot tokens, Z.ai keys;
- PEM private key blocks, with or without an `END` line;
- JWTs, passwords inside URLs, `Bearer` and `Basic` credentials, and
  secret-looking query parameters such as `?key=` or `&token=`;
- quoted values after a secret-looking name, such as `apiKey: "…"` or
  `password = "…"`;
- `UPPER_SNAKE` values such as `OPENROUTER_API_KEY=…`, and `.env`-style lines
  such as `db_password=…` at the start of a line of tool output.

Obvious placeholders (`$HOME`, `<token>`, `xxx`) are left alone. Every changed
file is parsed again line by line, and a file that no longer parses as JSON
stops the run.

It is pattern-based. A secret with an unusual shape gets through, for example a
lowercase `password: value` in YAML-style config, or a random token that has no
recognisable name.

When checking for leftovers by hand, require a leading word boundary
(`\bhf_…`). Random base64url data contains `hf_`, `ghu_` and `AIza` by chance
and gets counted as tokens without it.

`redact.py` fingerprints its own rules. When the file changes, the next run
stages every session again so that the new rules are applied everywhere.

## Bucket commands

- `hf buckets sync <dir> hf://buckets/<bucket>/<folder> [--dry-run]` copies the
  contents of `<dir>` into the folder, comparing size and modification time.
  Its plan is JSON lines: a header with a `summary`, then one `operation` per
  file with an `action` and a `path` relative to the folder. Unchanged files
  are listed as `"action": "skip"`. It never deletes without `--delete`.
- `hf buckets list <bucket> --recursive --format json` gives `path`, `size`,
  `mtime` and `uploaded_at` for each file.
- `hf buckets info <bucket>` tells whether it is private.
- `hf buckets remove <bucket>/<folder> --recursive --include "<pattern>"` takes
  `--dry-run` and `--yes`, and is permanent. The pattern is matched against the
  path from the bucket root, with `*` crossing `/`: to delete a nested
  `opencode/opencode/…`, the pattern is `opencode/opencode/*`. Always check the
  preview's count.
- Hub web pages answer 401 to a bearer token; only the API and the `hf` CLI
  accept it.

## Verifying by hand

Sync the whole bucket into an empty folder, compare every file with the cache by
SHA-256, and search the downloaded copy for key formats with word boundaries:

```bash
hf buckets sync hf://buckets/<bucket> /tmp/bucket-copy
python3 scripts/redact.py --scan /tmp/bucket-copy
```

## Pitfalls

- Folder names under `~/.claude/projects`, `~/.factory/sessions` and
  `~/.pi/agent/sessions` start with `-`. Core utilities read them as options:
  put them after `--`, or use Python, which `sync_traces.py` does.
- A background job stopped through its shell wrapper can leave its child
  running. Check `pgrep -x python3 -a` before starting the same work again.
