"""The parts of sync_traces that decide what is staged and how the result is checked.
Run: python3 test_sync_traces.py"""

import collections
import contextlib
import io
import json
import pathlib
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import sync_traces
from sync_traces import RULESET_KEY, Manifest, compare, digest, parse_session_ids, session_files, stable_digest, stage


def write(path: pathlib.Path, text: str) -> pathlib.Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def compress(path: pathlib.Path, content: bytes) -> pathlib.Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as output:
        subprocess.run(["zstd", "-q", "-c"], input=content, stdout=output, check=True)
    return path


def make_opencode(home: pathlib.Path) -> None:
    """An OpenCode database with one session, with the tables the converter reads."""
    database = home / ".local/share/opencode/opencode.db"
    database.parent.mkdir(parents=True)
    db = sqlite3.connect(database)
    db.executescript(
        """
        create table session_v2 (id text, parent_id text, directory text, title text, time_created integer);
        create table session (id text, parent_id text, directory text, title text, time_created integer);
        create table session_message (id text, session_id text, type text, time_created integer, seq integer, data text);
        create table message (id text, session_id text, time_created integer, data text);
        create table part (message_id text, id text, session_id text, time_created integer, data text);
        """
    )
    db.execute("insert into session_v2 values ('ses_1', null, '/code', 'A title', 1760000000000)")
    db.execute(
        "insert into session_message values ('msg_1', 'ses_1', 'user', 1760000000000, 0, ?)",
        (json.dumps({"text": "hello", "time": {"created": 1760000000000}}),),
    )
    db.commit()
    db.close()


def make_antigravity(home: pathlib.Path) -> None:
    """An Antigravity store with one conversation that has a transcript."""
    records = [
        {"type": "USER_INPUT", "source": "USER_EXPLICIT", "status": "DONE", "step_index": 0, "created_at": "2026-11-20T10:00:00Z", "content": "hello"},
        {"type": "PLANNER_RESPONSE", "source": "MODEL", "status": "DONE", "step_index": 1, "created_at": "2026-11-20T10:00:05Z", "content": "hi", "thinking": "", "tool_calls": [], "model": "m"},
    ]
    logs = home / ".gemini/antigravity-cli/brain/0190a1b2-c3d4-7e5f-8a6b-0c1d2e3f4a5b/.system_generated/logs"
    write(logs / "transcript_full.jsonl", "\n".join(json.dumps(record) for record in records) + "\n")


class SessionFilesTest(unittest.TestCase):
    def test_every_session_under_its_name_without_zst_and_nothing_else(self):
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            plain = write(root / "a.jsonl", "{}")
            nested = write(root / "sub/-dash-dir/c.jsonl", "{}")
            compressed = compress(root / "sub/d.jsonl.zst", b"{}")
            write(root / "notes.txt", "not a session")
            write(root / "e.jsonl.bak", "not a session either")
            self.assertEqual(
                session_files(root), [("a.jsonl", plain), ("sub/-dash-dir/c.jsonl", nested), ("sub/d.jsonl", compressed)]
            )

    def test_the_plain_file_wins_over_its_compressed_twin(self):
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            plain = write(root / "x.jsonl", "{}")
            write(root / "x.jsonl.zst", "compressed")
            self.assertEqual(session_files(root), [("x.jsonl", plain)])


class ManifestTest(unittest.TestCase):
    def test_current_only_when_the_source_state_is_known_and_the_staged_file_exists(self):
        with tempfile.TemporaryDirectory() as directory:
            cache = pathlib.Path(directory)
            manifest = Manifest(cache / "manifest.json")
            staged = write(cache / "staging/a.jsonl", "{}")
            self.assertFalse(manifest.is_current("a.jsonl", "10:20", staged))
            manifest.stamps["a.jsonl"] = "10:20"
            self.assertTrue(manifest.is_current("a.jsonl", "10:20", staged))
            self.assertFalse(manifest.is_current("a.jsonl", "10:21", staged), "the source changed")
            staged.unlink()
            self.assertFalse(manifest.is_current("a.jsonl", "10:20", staged), "the staged copy is gone")
            staged.write_text("{}")
            manifest.save()
            self.assertEqual(Manifest(cache / "manifest.json").stamps, {"a.jsonl": "10:20"})

    def test_a_change_of_rules_forgets_every_session_exactly_once(self):
        with tempfile.TemporaryDirectory() as directory:
            manifest = Manifest(pathlib.Path(directory) / "manifest.json")
            self.assertFalse(manifest.drop_if_rules_changed("rules-v1"), "a first run has nothing to forget")
            manifest.stamps["a.jsonl"] = "10:20"
            self.assertTrue(manifest.drop_if_rules_changed("rules-v2"))
            self.assertEqual(manifest.stamps, {RULESET_KEY: "rules-v2"})
            self.assertFalse(manifest.drop_if_rules_changed("rules-v2"))


class DigestTest(unittest.TestCase):
    def test_ignored_fields_do_not_count(self):
        with tempfile.TemporaryDirectory() as directory:
            first = write(pathlib.Path(directory) / "first.jsonl", '{"uuid": "1", "timestamp": "now", "text": "same"}\n')
            second = write(pathlib.Path(directory) / "second.jsonl", '{"text": "same", "timestamp": "later", "uuid": "2"}\n')
            other = write(pathlib.Path(directory) / "other.jsonl", '{"uuid": "1", "timestamp": "now", "text": "changed"}\n')
            ignored = ("timestamp", "uuid")
            self.assertEqual(stable_digest(first, ignored), stable_digest(second, ignored))
            self.assertNotEqual(stable_digest(first, ignored), stable_digest(other, ignored))
            self.assertNotEqual(stable_digest(first), stable_digest(second))

    def test_digest_matches_sha256(self):
        with tempfile.TemporaryDirectory() as directory:
            sample = write(pathlib.Path(directory) / "sample.jsonl", '{"ok": true}\n')
            self.assertEqual(digest(sample), stable_digest(sample))


class StagingTest(unittest.TestCase):
    """stage() against a temporary cache; the real folders and HOME are replaced."""

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.cache = pathlib.Path(self.temporary.name)
        self.manifest = Manifest(self.cache / "manifest.json")
        for name in ("COPIED", "generate", "HOME"):
            self.addCleanup(setattr, sync_traces, name, getattr(sync_traces, name))

    def stage(self, folder: str) -> list[pathlib.Path]:
        return stage(folder, self.cache / "staging" / folder, self.cache / "incoming" / folder, self.manifest, collections.Counter())

    def staged(self, folder: str) -> list[tuple[str, ...]]:
        """The path of every staged file, as its parts below the folder."""
        return sorted(path.relative_to(self.cache / "staging" / folder).parts for path in (self.cache / "staging" / folder).rglob("*.jsonl"))

    def stage_with_real_converters(self, folder: str) -> None:
        """stage(), keeping the converters' summaries out of the test output."""
        with contextlib.redirect_stdout(io.StringIO()):
            self.stage(folder)

    @unittest.skipUnless(shutil.which("zstd"), "needs zstd")
    def test_copied_sessions_are_staged_once_and_again_only_when_they_change(self):
        root = self.cache / "source"
        plain = write(root / "-project/a.jsonl", '{"a": 1}\n')
        compress(root / "-project/b.jsonl.zst", b'{"b": 2}\n')
        write(root / "-project/screenshot.png", "not a session")
        sync_traces.COPIED = {"test": root}

        staged = self.stage("test")
        self.assertEqual(sorted(path.name for path in staged), ["a.jsonl", "b.jsonl"])
        self.assertEqual((self.cache / "staging/test/-project/b.jsonl").read_text(), '{"b": 2}\n')
        self.assertFalse((self.cache / "staging/test/-project/screenshot.png").exists())

        self.assertEqual(self.stage("test"), [], "nothing changed on disk")
        write(plain, '{"a": 1}\n{"a": 2}\n')
        self.assertEqual([path.name for path in self.stage("test")], ["a.jsonl"])

    def test_missing_zstd_raises_instead_of_silently_skipping(self):
        root = self.cache / "source"
        write(root / "b.jsonl.zst", "not-actually-decompressed")
        sync_traces.COPIED = {"test": root}
        with mock.patch("sync_traces.shutil.which", return_value=None):
            with self.assertRaisesRegex(RuntimeError, "zstd is required"):
                self.stage("test")

    def test_failed_copy_is_counted_as_skipped(self):
        root = self.cache / "source"
        write(root / "a.jsonl", '{"a": 1}\n')
        sync_traces.COPIED = {"test": root}
        stats: collections.Counter = collections.Counter()
        with mock.patch("sync_traces.copy_session", side_effect=OSError("disk full")):
            with contextlib.redirect_stdout(io.StringIO()):
                fresh = stage("test", self.cache / "staging/test", self.cache / "incoming/test", self.manifest, stats)
        self.assertEqual(fresh, [])
        self.assertEqual(stats["skipped"], 1)

    def test_converted_sessions_are_staged_again_only_when_their_content_differs(self):
        content = {"one.jsonl": '{"n": 1}\n', "two.jsonl": '{"n": 2}\n'}

        def generate(folder: str, out: pathlib.Path) -> pathlib.Path:
            for name, text in content.items():
                write(out / name, text)
            return out

        sync_traces.generate = generate
        self.assertEqual(sorted(path.name for path in self.stage("made-up")), ["one.jsonl", "two.jsonl"])
        self.assertFalse((self.cache / "incoming/made-up").exists(), "the scratch folder is cleaned up")
        self.assertEqual(self.stage("made-up"), [], "the converter rewrote the files, but with the same content")
        content["two.jsonl"] = '{"n": 2}\n{"n": 3}\n'
        self.assertEqual([path.name for path in self.stage("made-up")], ["two.jsonl"])

    def test_fields_a_converter_stamps_anew_do_not_make_a_session_look_changed(self):
        state = {"uuid": "first"}

        def generate(folder: str, out: pathlib.Path) -> pathlib.Path:
            write(out / "a.jsonl", json.dumps({"uuid": state["uuid"], "timestamp": "now", "parentUuid": None, "text": "same"}) + "\n")
            return out

        sync_traces.generate = generate
        self.assertEqual([path.name for path in self.stage("hermes")], ["a.jsonl"])
        state["uuid"] = "second"
        self.assertEqual(self.stage("hermes"), [])

    def test_a_folder_nested_inside_its_own_name_is_refused(self):
        def generate(folder: str, out: pathlib.Path) -> pathlib.Path:
            write(out / folder / "x.jsonl", "{}")
            return out

        sync_traces.generate = generate
        with self.assertRaisesRegex(RuntimeError, "own name"):
            self.stage("made-up")

    def test_opencode_sessions_land_under_their_year_folders(self):
        make_opencode(self.cache)
        sync_traces.HOME = self.cache
        self.stage_with_real_converters("opencode")
        (parts,) = self.staged("opencode")
        self.assertEqual(parts[0], "2025")
        self.assertTrue(re.fullmatch(r"\d{2}", parts[1]), parts)
        self.assertNotIn("opencode", parts)
        self.assertTrue(parts[-1].endswith("_a-title_ses_1.jsonl"), parts)

    def test_opencode_v2_only_database_reads_session_part(self):
        database = self.cache / ".local/share/opencode/opencode.db"
        database.parent.mkdir(parents=True)
        db = sqlite3.connect(database)
        db.executescript(
            """
            create table session_v2 (id text, parent_id text, directory text, title text, time_created integer);
            create table session_message (id text, session_id text, type text, time_created integer, seq integer, data text);
            create table session_part (message_id text, session_id text, ordinal integer, type text, call_id text, time_created integer, time_updated integer, data text);
            """
        )
        db.execute("insert into session_v2 values ('ses_v2', null, '/code', 'V2 only', 1760000000000)")
        db.execute(
            "insert into session_message values ('msg_u', 'ses_v2', 'user', 1760000000000, 0, ?)",
            (json.dumps({"text": "check", "files": [{"name": "shot.png", "mime": "image/png"}], "time": {"created": 1760000000000}}),),
        )
        db.execute(
            "insert into session_message values ('msg_a', 'ses_v2', 'assistant', 1760000001000, 1, ?)",
            (json.dumps({"model": {"providerID": "p", "id": "m"}, "content": [], "time": {"created": 1760000001000}}),),
        )
        db.execute(
            "insert into session_part values ('msg_a', 'ses_v2', 0, 'reasoning', null, 1760000001000, 1760000001000, ?)",
            (json.dumps({"type": "reasoning", "text": "thinking"}),),
        )
        db.execute(
            "insert into session_part values ('msg_a', 'ses_v2', 1, 'tool', 'call_1', 1760000001000, 1760000001000, ?)",
            (json.dumps({
                "type": "tool",
                "id": "call_1",
                "name": "read",
                "state": {
                    "status": "completed",
                    "input": {"path": "x"},
                    "content": [
                        {"type": "text", "text": "ok"},
                        {"type": "file", "name": "preview.png", "mime": "image/png", "uri": "data:image/png;base64,AAAA"},
                    ],
                },
            }),),
        )
        db.execute(
            "insert into session_part values ('msg_a', 'ses_v2', 2, 'text', null, 1760000001000, 1760000001000, ?)",
            (json.dumps({"type": "text", "text": "done"}),),
        )
        db.commit()
        db.close()

        sync_traces.HOME = self.cache
        self.stage_with_real_converters("opencode")
        (parts,) = self.staged("opencode")
        lines = [json.loads(line) for line in (self.cache / "staging/opencode").joinpath(*parts).read_text().splitlines()]
        messages = [entry["message"] for entry in lines[1:]]
        self.assertEqual([m["role"] for m in messages], ["user", "assistant", "tool", "assistant"])
        self.assertIn("[file: shot.png]", messages[0]["content"])
        self.assertEqual(messages[1]["reasoningContent"], "thinking")
        self.assertEqual(messages[1]["model"], "p/m")
        self.assertEqual(messages[1]["toolCalls"][0]["id"], "call_1")
        self.assertEqual(messages[2]["toolCallId"], "call_1")
        self.assertEqual(messages[2]["content"], "ok\n[file: preview.png]")
        self.assertEqual(messages[3]["content"], "done")

    def test_antigravity_sessions_land_under_their_store_folders(self):
        make_antigravity(self.cache)
        sync_traces.HOME = self.cache
        self.stage_with_real_converters("antigravity")
        (parts,) = self.staged("antigravity")
        self.assertEqual(parts[0], "cli")
        self.assertNotIn("antigravity", parts)


class BucketSideTest(unittest.TestCase):
    def test_hermes_ids_are_the_last_column_below_the_header(self):
        listing = (
            "Title                        Workspace          Last Active   ID\n"
            "──────────────────────────────────────────────────────────────────────\n"
            "—                            oussama            2026-06-20    20260620_180358_e1031b\n"
            "Reversing a Binary Tree in   —                  2026-06-19    20260619_193259_89ae83\n"
        )
        self.assertEqual(parse_session_ids(listing), ["20260620_180358_e1031b", "20260619_193259_89ae83"])

    def test_staged_files_against_the_bucket(self):
        mine, theirs = {"a": 1, "b": 2, "c": 3}, {"a": 1, "b": 4, "d": 9}
        self.assertEqual(compare(mine, theirs), (["c"], ["b"], ["d"]))

    def test_upload_plan_counts_only_what_would_change(self):
        plan = (
            '{"type": "header", "summary": {"uploads": 2, "downloads": 0, "deletes": 0}}\n'
            '{"type": "operation", "action": "skip", "path": "same/a.jsonl", "reason": "identical", "size": 5}\n'
            '{"type": "operation", "action": "upload", "path": "x/a.jsonl", "size": 10}\n'
            '{"type": "operation", "action": "upload", "path": "y/b.jsonl", "size": 20}\n'
        )
        with tempfile.TemporaryDirectory() as directory:
            folder, empty = pathlib.Path(directory) / "full", pathlib.Path(directory) / "empty"
            write(folder / "a.jsonl", "{}")
            empty.mkdir()
            real_run = sync_traces.run
            sync_traces.run = lambda args, quiet=False: plan
            self.addCleanup(setattr, sync_traces, "run", real_run)
            self.assertEqual([entry["path"] for entry in sync_traces.upload_plan("me/traces", "pi", folder)], ["x/a.jsonl", "y/b.jsonl"])
            self.assertEqual(sync_traces.upload_plan("me/traces", "pi", empty), [], "an empty folder needs no plan")

    def test_dry_run_on_missing_bucket_counts_staged_sessions(self):
        with tempfile.TemporaryDirectory() as directory:
            tmp = pathlib.Path(directory)
            source = tmp / "src"
            write(source / "a.jsonl", '{"a": 1}\n')
            write(source / "b.jsonl", '{"b": 2}\n')
            out = io.StringIO()
            with (
                mock.patch.object(sync_traces, "CACHE", tmp / "cache"),
                mock.patch.object(sync_traces, "COPIED", {"pi": source}),
                mock.patch.object(sync_traces, "CONVERTED", ()),
                mock.patch.object(sync_traces, "ensure_bucket", return_value=False),
                mock.patch("sync_traces.subprocess.run", return_value=subprocess.CompletedProcess(["hf"], 0)),
                mock.patch("sync_traces.redact.redact_files", return_value=[]),
                contextlib.redirect_stdout(out),
            ):
                code = sync_traces.sync("me/new-bucket", ["pi"], dry_run=True)
            self.assertEqual(code, 0)
            self.assertRegex(out.getvalue(), r"total\s+2\s+2\s+0\s+2")

    def test_converter_scripts_print_usage_without_args(self):
        scripts_dir = pathlib.Path(__file__).resolve().parent
        for name in ("export_antigravity.py", "export_opencode.py"):
            result = subprocess.run([sys.executable, str(scripts_dir / name)], capture_output=True, text=True)
            self.assertEqual(result.returncode, 2, name)
            self.assertIn("Usage:", result.stderr, name)
            self.assertNotIn("IndexError", result.stderr, name)


if __name__ == "__main__":
    unittest.main()
