#!/usr/bin/env python3
"""Secret and identifier scan for this repository (standard library only, Python 3.6+). Installed by tfg.

Two layers:
  * generic patterns, below: private keys, credential assignments, full OCIDs, cloud GUIDs, private IPs, tokens;
  * local deny terms from env/deny_terms.local.txt (gitignored), one per line, '#' for comments. They keep
    customer and environment names out of the repo without writing those names into it.

Usage: check_secrets.py [--all] [files...]
  no arguments  scan what is staged (the index, not the working copy): the pre-commit mode
  --all         scan every tracked file
  files         scan those files as they are on disk

A documented false positive is marked on its line with 'check_secrets: allow' (every generic pattern) or
'check_secrets: allow=<rule>[,<rule>]' (rule = the pattern name in lower case, '-' for spaces, e.g.
allow=private-ipv4). No marker ever skips a local deny term. A deny term is never printed.
"""
import os
import re
import subprocess
import sys

PATTERNS = [
    ("private key block", re.compile(r"-----BEGIN (?:RSA |OPENSSH |EC |DSA |ENCRYPTED )?PRIVATE KEY-----")),
    # the value must not be a placeholder or a bare identifier (password=password); real secrets have digits/symbols
    ("credential assignment", re.compile(r"(?i)\b(?:password|passwd|pwd|secret|api[_-]?key|auth[_-]?token)\b\s*[:=](?!>)\s*['\"]?(?![<\[$*{>]|\s|$|\[SECRET\]|[A-Za-z_]+(?:[,)'\"\s]|$))[^\s'\"]{6,}")),  # check_secrets: allow (pattern definition)
    ("secret-like value", re.compile(r"(?i)[A-Za-z0-9_.-]*(?:pass(?:wd|word|phrase)?|pwd|secret)[A-Za-z0-9_.-]*['\"]?\s*[:=]\s*['\"]?"
                                     r"(?![/~<($]|\[SECRET\]|\*{3,})(?=[^\s'\"]{6,})(?=[^\s'\"]*[0-9#!$%&@^~+?])[^\s'\"]+")),  # check_secrets: allow (pattern definition)
    ("quoted secret value", re.compile(r"(?i)[A-Za-z0-9_.-]*(?:pass(?:wd|word|phrase)?|pwd|secret)[A-Za-z0-9_.-]*\s*[:=]\s*(['\"])(?!\[SECRET\]|\*|<)[^'\"\n]{3,}\1")),  # check_secrets: allow (pattern definition)
    ("full OCID", re.compile(r"\bocid1\.[a-z0-9]+\.oc[0-9]{1,2}\.[a-z0-9-]*\.[a-z0-9]{40,}\b")),
    # random (v4-style) GUIDs: cloud subscription and tenant ids. Upper-case Oracle doc anchors (GUID-...) are not flagged.
    ("GUID (subscription/tenant id?)", re.compile(r"(?i)(?<!GUID-)\b[0-9a-f]{8}-[0-9a-f]{4}-[0-46-9a-f][0-9a-f]{3}-[0-9a-f]{4}-[0-9a-f]{12}\b")),
    ("private IPv4", re.compile(r"\b(?:10\.\d{1,3}|192\.168|172\.(?:1[6-9]|2\d|3[01]))\.\d{1,3}\.\d{1,3}\b")),
    ("OCI PAR URL", re.compile(r"objectstorage\.[a-z0-9.-]+/p/[A-Za-z0-9_+.=-]{20,}")),
    ("Anthropic key", re.compile(r"sk-ant-[A-Za-z0-9_-]{20,}")),
    ("HTTP auth header", re.compile(r"(?i)\b(?:bearer|basic)\s+(?!\[SECRET\])(?=[A-Za-z0-9._~+/=-]*\d)[A-Za-z0-9._~+/=-]{16,}")),
    ("AWS access key id", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("GitHub token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{22,})")),
    ("API secret key (sk-)", re.compile(r"\bsk-(?!ant-)(?:proj-)?[A-Za-z0-9_-]{32,}")),
    ("JSON web token", re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}")),
    ("PuTTY private key", re.compile(r"PuTTY-User-Key-File-\d")),
    ("Azure storage account key", re.compile(r"(?i)AccountKey=(?!\[SECRET\])[A-Za-z0-9+/=]{40,}")),
    ("Azure SAS signature", re.compile(r"[?&]sig=(?!\[SECRET\])[A-Za-z0-9%+/=]{20,}")),
    ("hex token", re.compile(r"(?i)\b(?:token|api[_-]?key|secret|signature|auth)\b[\"']?\s*[:=]?\s*[\"']?[0-9a-f]{32,}\b")),  # check_secrets: allow (pattern definition)
]
ALLOW = re.compile(r"(?i)check_secrets: allow(?:=([a-z0-9,()?/-]+))?")
SKIP_EXT = (".png", ".jpg", ".jpeg", ".gif", ".ico", ".pdf", ".zip", ".gz", ".tgz", ".whl", ".pyz")


def repo_root():
    try:
        return subprocess.check_output(["git", "rev-parse", "--show-toplevel"], universal_newlines=True,
                                       stderr=subprocess.DEVNULL).strip()
    except (OSError, subprocess.CalledProcessError):
        return os.getcwd()


ROOT = repo_root()


def rule_slug(name):
    return re.sub(r"[^a-z0-9()?/]+", "-", name.lower()).strip("-")


def deny_terms():
    path = os.path.join(ROOT, "env", "deny_terms.local.txt")
    if not os.path.isfile(path):
        return []
    with open(path, encoding="utf-8", errors="replace") as f:
        return [t.strip() for t in f if t.strip() and not t.lstrip().startswith("#")]


def git_paths(args):
    """Paths from git, NUL-separated, so unusual file names are never C-quoted and skipped."""
    out = subprocess.check_output(["git"] + args, cwd=ROOT)
    return [p.decode("utf-8", "surrogateescape") for p in out.split(b"\0") if p]


def index_entries(args):
    """-> [(mode, path)] from `git ls-files -s -z` or `git diff --cached --raw -z` style output."""
    out = subprocess.check_output(["git"] + args, cwd=ROOT)
    entries = []
    if args[0] == "ls-files":
        for rec in out.split(b"\0"):
            if rec:
                meta, path = rec.split(b"\t", 1)
                entries.append((meta.split()[0].decode(), path.decode("utf-8", "surrogateescape")))
        return entries
    parts = out.split(b"\0")
    i = 0
    while i < len(parts) - 1:
        meta = parts[i].decode()
        if not meta.startswith(":"):
            i += 1
            continue
        fields = meta[1:].split()
        status = fields[4]
        path = parts[i + 1].decode("utf-8", "surrogateescape")
        i += 3 if status[:1] in ("R", "C") else 2
        if status[:1] in ("R", "C"):
            path = parts[i - 1].decode("utf-8", "surrogateescape")
        entries.append((fields[1], path))
    return entries


def targets(argv):
    """-> (paths, staged, submodules)."""
    if "--all" in argv:
        entries = index_entries(["ls-files", "-s", "-z"])
        staged = False
    else:
        named = [a for a in argv if not a.startswith("--")]
        if named:
            return named, False, []
        # every staged change except deletions (type changes included: a link replaced by a file)
        entries = index_entries(["diff", "--cached", "--raw", "-z", "--no-abbrev", "--diff-filter=d"])
        staged = True
    subs = [p for mode, p in entries if mode == "160000"]
    return [p for mode, p in entries if mode != "160000"], staged, subs


def read(path, staged):
    if staged:
        # a staged file that cannot be read stops the scan: it is never passed unseen
        blob = subprocess.check_output(["git", "cat-file", "blob", ":" + path], cwd=ROOT)
        return blob.decode("utf-8", "replace")
    full = os.path.join(ROOT, path) if not os.path.isabs(path) else path
    if os.path.islink(full) or not os.path.isfile(full):
        return None
    with open(full, encoding="utf-8", errors="replace") as f:
        return f.read()


def scan(path, text, terms, shown):
    hits = 0
    for n, line in enumerate(text.splitlines(), 1):
        m = ALLOW.search(line)
        allowed = None if not m else ("*" if not m.group(1) else set(m.group(1).split(",")))
        body = ALLOW.sub(" ", line)  # the marker itself is not a finding
        for name, rx in PATTERNS:
            if allowed == "*" or (allowed and rule_slug(name) in allowed):
                continue
            if rx.search(body):
                print("%s:%d: %s" % (shown, n, name))
                hits += 1
        for rx in terms:  # the whole line, marker included
            if rx.search(line):
                print("%s:%d: local deny term" % (shown, n))
                hits += 1
    return hits


def main(argv):
    terms = [re.compile(re.escape(t), re.I) for t in deny_terms()]
    paths, staged, subs = targets(argv)
    hits = 0
    for sub in subs:
        named = any(rx.search(sub) for rx in terms)
        print("skipped %s (submodule)" % ("<a path that matches a local deny term>" if named else sub))
        if named:
            print("<a path that matches a local deny term>: path matches a local deny term")
            hits += 1
    for path in paths:
        shown = path
        if any(rx.search(path) for rx in terms):
            # the path itself names something that must not be in the repo; never print it
            shown = "<a path that matches a local deny term>"
            print("%s: path matches a local deny term (find it with: git ls-files | grep -i -f "
                  "env/deny_terms.local.txt)" % shown)
            hits += 1
        if path.lower().endswith(SKIP_EXT):
            continue
        text = read(path, staged)
        if text is not None:
            hits += scan(path, text, terms, shown)
    if hits:
        print("check_secrets: %d finding(s). Fix them, or mark a documented false positive with "
              "'check_secrets: allow=<rule>'." % hits)
        return 1
    if not terms:
        print("check_secrets: OK (env/deny_terms.local.txt is missing, so environment names were not checked)")
    else:
        print("check_secrets: OK")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
