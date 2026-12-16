# skills

Agent skills I use, shared as-is. No support promised, but issues and PRs are welcome.

## What's here

- [`hf-agent-traces`](hf-agent-traces/SKILL.md) — upload or update your coding-agent
  sessions (Claude Code, Codex, OpenCode, Pi, Droid, Antigravity, Hermes) to a
  private Hugging Face bucket, redacted, for the Hub's trace viewer.

## Install

```bash
npx skills add bernoussama/skills --skill hf-agent-traces
```

Or clone and symlink the skill folder into the directory your agent reads:

```bash
git clone https://github.com/bernoussama/skills ~/skills
ln -s ~/skills/hf-agent-traces ~/.claude/skills/hf-agent-traces
```

For OpenCode and other harnesses that use `~/.agents/skills`, link there instead:

```bash
ln -s ~/skills/hf-agent-traces ~/.agents/skills/hf-agent-traces
```

## hf-agent-traces quick start

Read [`hf-agent-traces/SKILL.md`](hf-agent-traces/SKILL.md) for the full rules.
The short version:

```bash
export HF_AGENT_TRACES_BUCKET="<hf-username>/agent-traces"
python3 hf-agent-traces/scripts/sync_traces.py --dry-run   # redact and show the upload plan
python3 hf-agent-traces/scripts/sync_traces.py             # upload and verify
```

Requires the `hf` CLI (logged in with `hf auth login`), `zstd`, and `rg`.
The bucket is created private if it does not exist, and the script refuses to
upload to a public bucket.

Redaction is pattern-based: it catches common key formats, tokens, PEM blocks,
JWTs, URL credentials and secret-looking assignments, and can miss a secret with
an unusual shape. Keep the bucket private and skim the dry run on your first pass.

## Tests

```bash
python3 hf-agent-traces/scripts/test_redact.py
python3 hf-agent-traces/scripts/test_sync_traces.py
```
