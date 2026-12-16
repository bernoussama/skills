#!/usr/bin/env python3
"""Redact credentials in place from trace files (agent session JSONL).

Replaced: known key formats anywhere in the text, PEM private key blocks, JWTs,
passwords inside URLs, Bearer/Basic credentials, secret-looking URL query
parameters, secret-looking `name=value` environment lines, quoted values
assigned to secret-looking names, and UPPER_SNAKE KEY/TOKEN/SECRET/PASSWORD
values. This is pattern-based, so a secret with an unusual shape can still get
through. Needs ripgrep, which skips the files that cannot contain a match.

Usage: redact.py [--scan] PATH ...   every .jsonl under each PATH (a file is
                                    taken as it is), in place; --scan only
                                    reports what would be replaced
"""

import collections
import hashlib
import json
import multiprocessing
import pathlib
import re
import subprocess
import sys
from concurrent.futures import ProcessPoolExecutor

REDACTED = "[REDACTED]"
# Fingerprint of these rules: callers compare it to decide whether files redacted
# by an older version of this file have to be done again.
RULESET = hashlib.sha256(pathlib.Path(__file__).read_bytes()).hexdigest()[:16]
KEY = (
    r"sk-ant-[A-Za-z0-9_-]{20,}|sk-or-v1-[A-Za-z0-9]{32,}|sk-(?:proj-)?[A-Za-z0-9_-]{32,}"
    r"|hf_[A-Za-z0-9]{30,}|gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{30,}"
    r"|AKIA[0-9A-Z]{16}\b|AIza[0-9A-Za-z_-]{35}\b|xox[baprs]-[A-Za-z0-9-]{10,}"
    r"|[sr]k_(?:live|test)_[A-Za-z0-9]{20,}|gsk_[A-Za-z0-9]{40,}"
    r"|[0-9]{8,10}:AA[A-Za-z0-9_-]{33}\b|[0-9a-f]{32}\.[A-Za-z0-9]{16}\b"
)
# A PEM body is base64 and whitespace; inside JSON strings its newlines are escaped.
PEM_CHARS = r"(?:\\+[nrt\\/]|\\\\|[A-Za-z0-9+/=]|\s)"

# Rules matched in one pass over the text. Each starts with characters that are
# rare in ordinary text, which lets the regex engine skip most of it. That is
# also why none of them starts with `\b`: see BOUNDARY.
MARK = {
    "pem": rf"-----BEGIN [A-Z ]*PRIVATE KEY-----{PEM_CHARS}*?-----END [A-Z ]*PRIVATE KEY-----",
    "pem_open": rf"-----BEGIN [A-Z ]*PRIVATE KEY-----{PEM_CHARS}{{40,}}",  # block without an END line
    "key": KEY,
    "jwt": r"eyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b",
    "bearer": r"(?:Bearer|Basic)\s+(?P<bearer_pass>[A-Za-z0-9+/=_.-]{16,})",
    "query": (
        r"(?i:[?&](?:key|api[_-]?key|apikey|access[_-]?token|auth[_-]?token|token|secret"
        r"|client[_-]?secret|sig|signature|password|passwd)=)(?P<query_pass>[^\s&\"'<>\\]{8,})"
    ),
}
PASS = {"bearer": "bearer_pass", "query": "query_pass"}
MARK_PATTERN = re.compile("|".join(f"(?P<{name}>{rule})" for name, rule in MARK.items()))
# Rules that must start at a word boundary. Checked in the replacement instead of
# with a leading `\b`, which would stop the engine from skipping ordinary text.
BOUNDARY = {"key", "jwt", "bearer"}

# The remaining rules start from a rare word and only then look at its context.
NAME_WORD = re.compile(r"key|secret|token|password|passwd|passphrase", re.I)
KEY_PREFIX = re.compile(r"(?:api|access|secret|private|auth|signing|encryption|master)[_-]?$", re.I)
IDENTIFIER = re.compile(r"[A-Za-z0-9_]")
ASSIGNED = re.compile(r'\\?["\']?\s*(?::|=>|=)\s*\\?["\']([^\s"\'\\]{12,})\\?["\']')
# Start of a line of tool output: after an escaped or real newline. Only there, and
# only without spaces around `=`, is a bare `name=value` treated as a secret, so
# that code such as `token = tokenizer.encode(x)` is left alone.
LINE_START = re.compile(r"(?:\\+n|\n)[ \t]*(?:export[ \t]+)?\Z")
ENV_LINE_VALUE = re.compile(r"[^\s\"'\\$`]{8,}")
ENV_WORD = re.compile(r"KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIALS?")
UPPER_NAME = re.compile(r"[A-Z0-9_]")
ENV = re.compile(r"(?![A-Z])(?:_[A-Z0-9_]+)?=([^\s\"'\\]{8,})")
SCHEME = re.compile("://")
URL = re.compile(r"\b[a-z][a-z0-9+.-]*://[^:/\s\"'\\@]+:([^@/\s\"'\\]+)(?=@[A-Za-z0-9\[])")

PLACEHOLDER = re.compile(r"^[xX*_=-]+$|\*{3,}")
# Environment values that are paths, code, numbers or booleans rather than secrets.
NOT_AN_ENV_SECRET = re.compile(r"^[~./]|\(|^\d+$|^(?:true|false|null|none)$|environ|env\.", re.I)
# Anything a rule can match contains one of these, so a file without them is clean.
TRIGGER = (
    r"sk-|hf_|gh[pousr]_|github_pat_|AKIA|AIza|xox[baprs]|[sr]k_(?:live|test)_|gsk_|eyJ|://|Bearer|Basic"
    r"|-----BEGIN|[0-9]{8,10}:AA|[0-9a-f]{32}\.[A-Za-z0-9]{16}|KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIALS?"
    r"|(?i:key|secret|token|password|passwd|passphrase|sig)"
)


def skip(rule: str, value: str) -> bool:
    not_a_secret = rule.startswith("env") and bool(NOT_AN_ENV_SECRET.search(value))
    return value == REDACTED or bool(PLACEHOLDER.search(value)) or not_a_secret


def name_spans(text: str) -> list[tuple]:
    """Values after a secret-looking name: a quoted `password = "..."`, or a bare
    `db_password=...` at the start of a line of .env output."""
    found = []
    for word in NAME_WORD.finditer(text):
        end = word.end()
        if end < len(text) and IDENTIFIER.match(text[end]):  # keyboard, tokenizer, my_password_value
            continue
        start = word.start()
        # the client_ in client_secret; an escaped character such as the n of \n is not part of it
        while start and IDENTIFIER.match(text[start - 1]) and text[start - 2:start - 1] != "\\":
            start -= 1
        if word.group().lower() == "key" and not KEY_PREFIX.search(text, start, word.start()):
            continue
        context = ASSIGNED.match(text, end)
        if context:
            found.append((*context.span(1), "assigned", context.group(1)))
        if text[end:end + 1] == "=" and (start == 0 or LINE_START.search(text, max(start - 48, 0), start)):
            value = ENV_LINE_VALUE.match(text, end + 1)
            if value:
                found.append((*value.span(), "env_line", value.group()))
    return found


def env_spans(text: str) -> list[tuple]:
    """`AWS_SECRET_ACCESS_KEY=...`: the value after an UPPER_SNAKE secret-looking name."""
    found = []
    for word in ENV_WORD.finditer(text):
        start = word.start()
        while start and UPPER_NAME.match(text[start - 1]):
            start -= 1
        # The keyword is the whole name, or follows a prefix such as AWS_SECRET_.
        if start < word.start() and not (text[start].isupper() and text[word.start() - 1] == "_"):
            continue
        context = ENV.match(text, word.end())
        if context:
            found.append((*context.span(1), "env", context.group(1)))
    return found


def url_spans(text: str) -> list[tuple]:
    """`scheme://user:password@host`: the password."""
    found, seen = [], set()
    for scheme in SCHEME.finditer(text):
        hit = URL.search(text, max(scheme.start() - 24, 0), scheme.start() + 2000)
        if hit and hit.start() <= scheme.start() < hit.end() and hit.span(1) not in seen:
            seen.add(hit.span(1))
            found.append((*hit.span(1), "url", hit.group(1)))
    return found


def redact(text: str) -> tuple[str, collections.Counter]:
    """Return the text with credentials replaced, and how many per rule."""
    counts: collections.Counter = collections.Counter()

    # Context rules first, as ranges of the text; a range that overlaps an earlier one is dropped.
    out, upto = [], 0
    for start, end, rule, value in sorted(name_spans(text) + env_spans(text) + url_spans(text)):
        if start < upto:
            continue
        if not skip(rule, value):
            counts[rule] += 1
            out += [text[upto:start], REDACTED]
            upto = end
    text = "".join(out) + text[upto:]

    def replace(match: re.Match) -> str:
        rule = next(name for name in MARK if match.group(name) is not None)
        before = text[match.start() - 1] if match.start() else ""
        if rule in BOUNDARY and (before.isalnum() or before == "_"):
            return match.group(0)
        captured = PASS.get(rule)
        if captured is None:
            counts[rule] += 1
            return "[REDACTED PRIVATE KEY]" if rule.startswith("pem") else REDACTED
        if skip(rule, match.group(captured)):
            return match.group(0)
        counts[rule] += 1
        start, end = match.span(captured)
        return f"{match.group(0)[:start - match.start()]}{REDACTED}{match.group(0)[end - match.start():]}"

    return MARK_PATTERN.sub(replace, text), counts


def is_json(line: str) -> bool:
    try:
        json.loads(line)
        return True
    except ValueError:
        return False


def process(job: tuple[pathlib.Path, bool]) -> tuple[collections.Counter, int]:
    """Redact one file in place; return the replacements per rule and 1 if it changed."""
    path, scan = job
    original = path.read_bytes().decode("utf-8", errors="surrogateescape")
    text, counts = redact(original)
    if not counts or scan:
        return counts, 0
    broken = sum(1 for line in text.split("\n") if line.strip() and not is_json(line)) - sum(
        1 for line in original.split("\n") if line.strip() and not is_json(line)
    )
    if broken > 0:
        raise ValueError(f"{path}: redaction broke {broken} JSON line(s)")
    path.write_bytes(text.encode("utf-8", errors="surrogateescape"))
    return counts, 1


def with_trigger(files: list[pathlib.Path]) -> list[pathlib.Path]:
    """The files that contain anything a rule can match; the others are clean."""
    found: list[pathlib.Path] = []
    for index in range(0, len(files), 200):
        batch = [str(p) for p in files[index:index + 200]]
        listing = subprocess.run(["rg", "-a", "--no-ignore", "--hidden", "-l", "-0", "-e", TRIGGER, *batch], capture_output=True)
        if listing.returncode not in (0, 1):
            raise RuntimeError(listing.stderr.decode())
        found += [pathlib.Path(p.decode()) for p in listing.stdout.split(b"\0") if p]
    return found


def redact_files(files: list[pathlib.Path], scan: bool = False) -> list[tuple[pathlib.Path, collections.Counter]]:
    """Redact the given files in place, or with scan only inspect them.

    Returns (file, replacements per rule) for every file that contains a trigger;
    a file left out of the result cannot contain a match.
    """
    files = with_trigger(files)
    files.sort(key=lambda p: p.stat().st_size, reverse=True)  # largest first, to balance the workers
    with ProcessPoolExecutor(mp_context=multiprocessing.get_context("fork")) as pool:
        results = pool.map(process, [(p, scan) for p in files], chunksize=4)
    return [(path, counts) for path, (counts, _) in zip(files, results)]


def main() -> None:
    scan = "--scan" in sys.argv
    files: list[pathlib.Path] = []
    for arg in sys.argv[1:]:
        if arg != "--scan":
            path = pathlib.Path(arg)
            files += [path] if path.is_file() else sorted(path.rglob("*.jsonl"))
    results = redact_files(files, scan)
    totals: collections.Counter = collections.Counter()
    for _, counts in results:
        totals.update(counts)
    touched = sum(1 for _, counts in results if counts)
    print(f"files with a trigger={len(results)} {'files with leftovers' if scan else 'files changed'}={touched}")
    for rule, n in totals.most_common():
        print(f"   {rule:<10} {n}")


if __name__ == "__main__":
    main()
