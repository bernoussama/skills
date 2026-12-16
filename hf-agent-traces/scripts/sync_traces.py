#!/usr/bin/env python3
"""Upload or update the agent traces in the Hugging Face bucket, redacted.

Stages every session into a local cache (copying, decompressing or converting
it), redacts what is new or changed since the last run, syncs the cache to the
private bucket and verifies the upload. A session that has not changed is not
touched, so a later run only takes as long as there are new sessions. Nothing is
ever deleted from the bucket.

Usage: sync_traces.py [--dry-run] [--bucket NAMESPACE/NAME] [--only FOLDER ...]
"""

import argparse
import collections
import hashlib
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import time

SCRIPTS = pathlib.Path(__file__).resolve().parent
sys.dont_write_bytecode = True  # keep the skill folder as it is
sys.path.insert(0, str(SCRIPTS))
import redact  # noqa: E402  (a sibling script, found through the path above)

BUCKET = os.environ.get("HF_AGENT_TRACES_BUCKET", "")
CACHE = pathlib.Path("~/.cache/hf-agent-traces").expanduser()
HOME = pathlib.Path.home()
RULESET_KEY = "__ruleset__"

# Folders copied from the agents' own session files. Only *.jsonl is taken, so the
# screenshots, memory and index files next to them are left out; a compressed
# `.jsonl.zst` session is decompressed. A missing folder means the agent is not installed.
COPIED = {
    "claude-code": HOME / ".claude/projects",
    "codex": HOME / ".codex/sessions",
    "codex-archive": HOME / ".codex/archived_sessions",
    "droid": HOME / ".factory/sessions",
    "pi": HOME / ".pi/agent/sessions",
}
# Folders converted from a database or another tool; see generate().
CONVERTED = ("opencode", "antigravity", "hermes")
# Fields a converter stamps anew on every run, which must not make an unchanged
# session look changed: Hermes gives every line a new timestamp and new ids.
VOLATILE = {"hermes": ("timestamp", "uuid", "parentUuid")}


def run(args: list, quiet: bool = False) -> str:
    """Run a command, raising RuntimeError on failure. Its output shows as it runs
    and is returned; with quiet it is only returned."""
    command = [str(arg) for arg in args]
    if quiet:
        result = subprocess.run(command, capture_output=True, text=True)
        output = result.stdout + result.stderr
    else:
        result = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        output = result.stdout
        print(output, end="" if output.endswith("\n") else "\n")
    if result.returncode != 0:
        raise RuntimeError(f"{' '.join(command)} failed:\n{output}")
    return output


def digest(path: pathlib.Path) -> str:
    hasher = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def stable_digest(path: pathlib.Path, ignore: tuple[str, ...] = ()) -> str:
    """SHA-256 of the file, or with ignore, of its JSON lines without those fields."""
    content = path.read_bytes()
    if ignore:
        kept = []
        for line in content.splitlines():
            if line.strip():
                entry = json.loads(line)
                for field in ignore:
                    entry.pop(field, None)
                kept.append(json.dumps(entry, sort_keys=True))
        content = "\n".join(kept).encode()
    return hashlib.sha256(content).hexdigest()


def session_files(root: pathlib.Path) -> list[tuple[str, pathlib.Path]]:
    """(name in the bucket, local file) for every session under root. A compressed
    `.jsonl.zst` session gets the name of its plain twin, and the plain one wins
    when both exist."""
    found: dict[str, pathlib.Path] = {}
    for pattern in ("*.jsonl.zst", "*.jsonl"):
        for path in root.rglob(pattern):
            if path.is_file():
                found[path.relative_to(root).as_posix().removesuffix(".zst")] = path
    return sorted(found.items())


def copy_session(source: pathlib.Path, target: pathlib.Path) -> None:
    """Copy a session file into the cache, decompressing a `.zst` one."""
    target.parent.mkdir(parents=True, exist_ok=True)
    if source.suffix == ".zst":
        if shutil.which("zstd") is None:
            raise RuntimeError("zstd is required to decompress .jsonl.zst sessions; install zstd and rerun")
        with target.open("wb") as output:
            subprocess.run(["zstd", "-dc", "--", str(source)], stdout=output, check=True)
    else:
        shutil.copyfile(source, target)


def parse_session_ids(listing: str) -> list[str]:
    """The session ids in the table printed by `hermes sessions list`: its last
    column, below the header and the rule under it."""
    return [fields[-1] for line in listing.splitlines()[2:] if (fields := line.split())]


def antigravity_stores() -> list[str]:
    """NAME=ROOT[:TITLES_DB] for every Antigravity store on this machine."""
    gemini = HOME / ".gemini"
    stores = []
    for name, folder in (("app", "antigravity"), ("cli", "antigravity-cli")):
        root = gemini / folder
        titles = root / "conversation_summaries.db"
        if (root / "brain").is_dir():
            stores.append(f"{name}={root}:{titles if titles.is_file() else ''}")
    acp = gemini / "antigravity-acp"
    if (acp / "brain").is_dir():
        stores.append(f"acp={acp}")
    for root in sorted((HOME / ".t3/userdata/providers/antigravity").glob("*/antigravity-acp")):
        if (root / "brain").is_dir():
            stores.append(f"t3={root}")
    return stores


def available(folder: str) -> bool:
    """Whether the agent behind a folder is installed."""
    if folder in COPIED:
        return COPIED[folder].is_dir()
    if folder == "opencode":
        return (HOME / ".local/share/opencode/opencode.db").is_file()
    if folder == "antigravity":
        return bool(antigravity_stores())
    return folder == "hermes" and shutil.which("hermes") is not None


def generate(folder: str, out: pathlib.Path) -> pathlib.Path:
    """Write the sessions of a converted folder under out. Returns the folder
    that holds them: the converters add a folder of their own, Hermes does not."""
    out.mkdir(parents=True)
    if folder == "opencode":
        run([sys.executable, "-I", SCRIPTS / "export_opencode.py", HOME / ".local/share/opencode/opencode.db", out])
        return out / "opencode"
    if folder == "antigravity":
        run([sys.executable, "-I", SCRIPTS / "export_antigravity.py", out, *antigravity_stores()])
        return out / "antigravity"
    for session_id in parse_session_ids(run(["hermes", "sessions", "list"], quiet=True)):
        name = re.sub(r"[^A-Za-z0-9_.-]", "_", session_id)
        run(["hermes", "sessions", "export", out / f"{name}.jsonl", "--format", "trace", "--session-id", session_id, "--yes"], quiet=True)
    return out


class Manifest:
    """Which source state each staged file was built from, so that unchanged
    sessions can be skipped."""

    def __init__(self, path: pathlib.Path) -> None:
        self.path = path
        self.stamps: dict[str, str] = json.loads(path.read_text()) if path.is_file() else {}

    def is_current(self, key: str, stamp: str, staged: pathlib.Path) -> bool:
        return self.stamps.get(key) == stamp and staged.is_file()

    def drop_if_rules_changed(self, ruleset: str) -> bool:
        """Sessions redacted by other rules are not trusted: forget them all.
        Returns whether that happened; a first run has nothing to forget."""
        if self.stamps.get(RULESET_KEY) == ruleset:
            return False
        known, self.stamps = self.stamps, {RULESET_KEY: ruleset}
        return bool(known)

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(self.stamps, indent=1, sort_keys=True))


def copy_sessions(folder: str, target_root: pathlib.Path, manifest: Manifest, stats: collections.Counter) -> list[pathlib.Path]:
    """Stage the folder's session files. Returns the files staged now, which still
    have to be redacted."""
    fresh: list[pathlib.Path] = []
    for name, source in session_files(COPIED[folder]):
        stats["sessions"] += 1
        target, key = target_root / name, f"{folder}/{name}"
        try:
            status = source.stat()
        except OSError as error:
            stats["skipped"] += 1
            print(f"could not read {key}: {error}")
            continue
        stamp = f"{status.st_size}:{status.st_mtime_ns}"
        if manifest.is_current(key, stamp, target):
            continue
        try:
            copy_session(source, target)
        except (OSError, subprocess.SubprocessError) as error:
            target.unlink(missing_ok=True)
            stats["skipped"] += 1
            print(f"could not stage {key}: {error}")
            continue
        manifest.stamps[key] = stamp
        fresh.append(target)
    return fresh


def convert_sessions(folder: str, target_root: pathlib.Path, incoming: pathlib.Path, manifest: Manifest, stats: collections.Counter) -> list[pathlib.Path]:
    """Stage the folder by converting it afresh. A converted session whose content
    is what was staged before is left as it is, already redacted. Returns the
    files staged now, which still have to be redacted."""
    fresh: list[pathlib.Path] = []
    shutil.rmtree(incoming, ignore_errors=True)
    written = generate(folder, incoming)
    for path in sorted(written.rglob("*.jsonl")):
        stats["sessions"] += 1
        name = path.relative_to(written).as_posix()
        target, key = target_root / name, f"{folder}/{name}"
        stamp = "sha256:" + stable_digest(path, VOLATILE.get(folder, ()))  # of the converted session, before redaction
        if not manifest.is_current(key, stamp, target):
            target.parent.mkdir(parents=True, exist_ok=True)
            os.replace(path, target)
            manifest.stamps[key] = stamp
            fresh.append(target)
    shutil.rmtree(incoming, ignore_errors=True)
    return fresh


def stage(folder: str, target_root: pathlib.Path, incoming: pathlib.Path, manifest: Manifest, stats: collections.Counter) -> list[pathlib.Path]:
    """Bring the staged copy of one folder up to date. Returns the files staged
    now, which still have to be redacted."""
    if folder in COPIED:
        fresh = copy_sessions(folder, target_root, manifest, stats)
    else:
        fresh = convert_sessions(folder, target_root, incoming, manifest, stats)
    if (target_root / folder).is_dir():
        # A folder nested in a folder of the same name is how a wrong path got
        # uploaded once: `opencode/opencode/...` next to the real files.
        raise RuntimeError(f"the staged copy of {folder} holds a folder of its own name, so its path would be wrong; nothing is uploaded")
    return fresh


def ensure_bucket(bucket: str, dry_run: bool) -> bool:
    """The bucket has to exist and be private; traces never go into a public one.
    Returns whether it exists (a dry run does not create it)."""
    info = subprocess.run(["hf", "buckets", "info", bucket, "--format", "json"], capture_output=True, text=True)
    if info.returncode == 0:
        if not json.loads(info.stdout)["private"]:
            raise RuntimeError(f"{bucket} is public: traces are not uploaded to a public bucket")
        return True
    if dry_run:
        print(f"{bucket} does not exist yet; a real run creates it as private")
        return False
    run(["hf", "buckets", "create", bucket, "--private"], quiet=True)
    return True


def upload_plan(bucket: str, folder: str, staged: pathlib.Path) -> list[dict]:
    """What syncing the folder would change, from the JSON lines `hf buckets sync`
    prints for a dry run. Unchanged files are listed too, as "skip" operations."""
    if not any(staged.rglob("*.jsonl")):
        return []
    plan = run(["hf", "buckets", "sync", staged, f"hf://buckets/{bucket}/{folder}", "--dry-run"], quiet=True)
    operations = []
    for line in plan.splitlines():
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if entry.get("type") == "operation" and entry.get("action") != "skip":
            operations.append(entry)
    return operations


def compare(mine: dict[str, int], theirs: dict[str, int]) -> tuple[list[str], list[str], list[str]]:
    """Staged files against the bucket, both as name → size: (missing from the
    bucket, there with another size, only in the bucket)."""
    missing = sorted(mine.keys() - theirs.keys())
    resized = sorted(name for name in mine.keys() & theirs.keys() if mine[name] != theirs[name])
    return missing, resized, sorted(theirs.keys() - mine.keys())


def sync(bucket: str, only: list[str] | None, dry_run: bool) -> int:
    if subprocess.run(["hf", "auth", "whoami"], capture_output=True).returncode != 0:
        raise RuntimeError("not logged in to Hugging Face: run `hf auth login` in a terminal first")
    exists = ensure_bucket(bucket, dry_run)

    staging = CACHE / "staging"
    manifest = Manifest(CACHE / "manifest.json")
    if manifest.drop_if_rules_changed(redact.RULESET):
        print("the redaction rules changed since the last run: every session is staged again")

    requested = only or [*COPIED, *CONVERTED]
    skipped = [folder for folder in requested if not available(folder)]
    if skipped:
        print(f"not installed, skipped: {', '.join(skipped)}")
    folders = [folder for folder in requested if available(folder)]
    stats: dict[str, collections.Counter] = {folder: collections.Counter() for folder in folders}

    fresh: list[pathlib.Path] = []
    try:
        for folder in folders:
            staged_now = stage(folder, staging / folder, CACHE / "incoming" / folder, manifest, stats[folder])
            stats[folder]["fresh"] = len(staged_now)
            fresh += staged_now
    finally:
        shutil.rmtree(CACHE / "incoming", ignore_errors=True)

    for path, replaced in redact.redact_files(fresh):
        stats[path.relative_to(staging).parts[0]]["redacted"] += sum(replaced.values())
    manifest.save()

    uploads: dict[str, list[dict]] = {}
    for folder in folders:
        if exists:
            uploads[folder] = upload_plan(bucket, folder, staging / folder)
            stats[folder]["upload"] = len(uploads[folder])
        else:
            uploads[folder] = []
            folder_staging = staging / folder
            stats[folder]["upload"] = sum(1 for _ in folder_staging.rglob("*.jsonl")) if folder_staging.is_dir() else 0

    total = collections.Counter()
    for folder in folders:
        total.update(stats[folder])
    show_skipped = total["skipped"] > 0
    header = f"\n{'folder':<14} {'sessions':>8} {'new/changed':>11} {'values redacted':>15} {'to upload':>9}"
    if show_skipped:
        header += f" {'skipped':>7}"
    print(header)
    for folder in folders:
        row = f"{folder:<14} {stats[folder]['sessions']:>8} {stats[folder]['fresh']:>11} {stats[folder]['redacted']:>15} {stats[folder]['upload']:>9}"
        if show_skipped:
            row += f" {stats[folder]['skipped']:>7}"
        print(row)
    footer = f"{'total':<14} {total['sessions']:>8} {total['fresh']:>11} {total['redacted']:>15} {total['upload']:>9}"
    if show_skipped:
        footer += f" {total['skipped']:>7}"
    print(footer)
    if dry_run:
        print("\ndry run: nothing was uploaded")
        return 0

    for folder in folders:
        if uploads[folder]:
            run(["hf", "buckets", "sync", staging / folder, f"hf://buckets/{bucket}/{folder}"], quiet=True)

    problems = []
    listing = {
        entry["path"]: entry["size"]
        for entry in json.loads(run(["hf", "buckets", "list", bucket, "--recursive", "--format", "json"], quiet=True))
        if entry.get("type") == "file"
    }
    gone = 0
    for folder in folders:
        mine = {path.relative_to(staging / folder).as_posix(): path.stat().st_size for path in (staging / folder).rglob("*.jsonl")}
        theirs = {name.removeprefix(f"{folder}/"): size for name, size in listing.items() if name.startswith(f"{folder}/")}
        missing, resized, extra = compare(mine, theirs)
        problems += [f"{folder}/{name}: missing from the bucket" for name in missing]
        problems += [f"{folder}/{name}: different size in the bucket" for name in resized]
        # A folder nested in a folder of the same name is a duplicate set of files,
        # not a session that was deleted on this machine.
        problems += [f"{folder}/{name}: a nested copy of the folder" for name in extra if name.startswith(f"{folder}/")]
        gone += sum(not name.startswith(f"{folder}/") for name in extra)
    if gone:
        print(f"\n{gone} session(s) in the bucket are no longer on this machine; they are kept.")

    # The largest uploads, fetched again and compared byte for byte.
    uploaded = [f"{folder}/{entry['path']}" for folder, entries in uploads.items() for entry in entries]
    uploaded.sort(key=lambda name: -(staging / name).stat().st_size)
    for name in uploaded[:5]:
        data = subprocess.run(["hf", "buckets", "cp", f"hf://buckets/{bucket}/{name}", "-"], capture_output=True, check=True).stdout
        if hashlib.sha256(data).hexdigest() != digest(staging / name):
            problems.append(f"{name}: the copy in the bucket differs from the staged file")

    if problems:
        raise RuntimeError("the bucket does not match the staged files:\n  " + "\n  ".join(problems[:20]))
    checked = min(len(uploaded), 5)
    again = f"; {checked} largest upload(s) fetched again and identical" if checked else ""
    print(f"\nverified: every staged session is in the bucket with the same size{again}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dry-run", action="store_true", help="stage and redact, show what would be uploaded, upload nothing")
    parser.add_argument("--bucket", default=BUCKET or None, help="Hugging Face bucket NAMESPACE/NAME (default: $HF_AGENT_TRACES_BUCKET)")
    parser.add_argument("--only", nargs="+", metavar="FOLDER", choices=[*COPIED, *CONVERTED], help="only these folders")
    args = parser.parse_args()
    if not args.bucket:
        parser.error("no bucket: pass --bucket NAMESPACE/NAME or set HF_AGENT_TRACES_BUCKET")
    started = time.monotonic()
    try:
        code = sync(args.bucket, args.only, args.dry_run)
    except (RuntimeError, OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        print(f"\nerror: {error}", file=sys.stderr)
        code = 1
    print(f"done in {time.monotonic() - started:.0f} s")
    return code


if __name__ == "__main__":
    sys.exit(main())
