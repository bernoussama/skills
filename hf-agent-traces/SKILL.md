---
name: hf-agent-traces
description: >-
  Upload the coding-agent traces on this machine (Claude Code, Codex, OpenCode,
  Pi, Droid, Antigravity, Hermes) to a private Hugging Face bucket, or update
  the ones already there, redacted, for the Hub's trace viewer. Use when the
  user asks to upload, sync, update or back up their agent traces, sessions or
  transcripts to Hugging Face, or mentions the agent-traces bucket.
---

# Hugging Face agent traces

`scripts/sync_traces.py` does the whole job in one command: it stages every
session into a local cache, redacts the new and changed ones, syncs the cache to
the bucket and verifies the upload. Sessions that have not changed are skipped.

## Run

Add the bucket to your shell config (e.g. `~/.bashrc` or `~/.zshrc`), or pass `--bucket NAMESPACE/NAME` on every run:

```bash
export HF_AGENT_TRACES_BUCKET="<hf-username>/agent-traces"
```

```bash
python3 scripts/sync_traces.py --dry-run     # stage and redact; show what would be uploaded
python3 scripts/sync_traces.py               # upload
python3 scripts/sync_traces.py --only opencode
```

The first run stages and uploads everything, which takes a few minutes. The
script stops on its own when `hf` is not logged in, the bucket is public,
redaction would break a file, or the bucket does not end up matching the cache.

## Before the first run

- `hf` CLI: `curl -LsSf https://hf.co/cli/install.sh | bash`
- Logged in: check `hf auth whoami`. If not, the user runs `hf auth login` in
  their own terminal. Never ask for a token in chat.
- `zstd` and `rg`, for Codex's compressed sessions and the redaction pre-check.
- `HF_AGENT_TRACES_BUCKET` set, or `--bucket` passed, to a bucket the logged-in
  account can write to.

The bucket is created as private when it is missing.

## Rules

- Upload only through the script. The session files on disk are unredacted;
  syncing them directly puts credentials back into the bucket.
- Keep the bucket private. Making it public needs the user's explicit request,
  after a warning that redaction is pattern-based and can miss a secret with an
  unusual shape.
- Never delete from the bucket unless asked. Deletions there are permanent.
- The cache (`~/.cache/hf-agent-traces`) holds redacted copies only and can be
  deleted; the next run rebuilds it.

## After a run

Report the table the script prints (sessions, new or changed, values redacted,
to upload) and its verification line. Say what it skipped and why. If it
stopped, give the error: staged sessions that were not uploaded stay staged and
go up on the next run.

## Not done by the script

- **Removing sessions from the bucket.** Preview with
  `hf buckets remove <bucket>/<folder> --recursive --include "<pattern>" --dry-run`,
  check that the preview lists exactly the intended files, then repeat with
  `--yes`. The pattern is matched against the path from the bucket root, so it
  starts with the folder's own name.
- **Looking at the traces.** The bucket page needs a signed-in browser; the
  in-app browser is not signed in.
- **Auditing the cache.** `python3 scripts/redact.py --scan ~/.cache/hf-agent-traces/staging`
- **Adding an agent that stores `.jsonl` sessions.** Add its folder to `COPIED`
  in `scripts/sync_traces.py`.
- **Adding an agent with another storage.** Write a converter that emits the
  Hub's Session Traces Format into a folder, add it to `generate()`, and rerun
  the tests. `export_antigravity.py` is the smaller example.
- **Antigravity conversations without a transcript.** They exist only as
  protobuf; the converter skips them and says how many.

For where each agent keeps its sessions, what each converter relies on, the
Session Traces Format and what the redaction covers, read [reference.md](reference.md).
