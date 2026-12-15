#!/usr/bin/env python3
"""aw: record every change to a private agents workspace.

The workspace is `.agents-workspace/` at the project root. Tasks, docs and
decisions use the Backlog.md file format (checked against Backlog.md 1.57.4)
inside `.agents-workspace/backlog/`, so Backlog.md's board can show them.
Next to it, aw keeps an append-only journal (`journal/YYYY-MM.md`).

Every write through aw does three things together:
  1. writes the task file (Backlog.md format),
  2. appends a comment on the task,
  3. appends one journal line: time | who | harness | item | change.

Direct edits (for example from the Backlog.md board) are allowed. `aw check`
reports them, and `aw check --record` or `aw round` writes their journal lines.

Standard library only. Python 3.8+.
"""

import argparse
import datetime as _dt
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

try:  # PyYAML is optional; a small built-in parser covers Backlog.md files.
    import yaml as _yaml  # type: ignore
except Exception:  # pragma: no cover
    _yaml = None

AW_VERSION = "1.6.1"  # major: incompatible command or format change; minor: features; patch: fixes
AW_FORMAT = 2
BACKLOG_FORMAT_VERSION = "1.57.4"
WS_DIR = ".agents-workspace"
BACKLOG_DIR = "backlog"
DEFAULT_STATUSES = ["Unknown", "To Do", "In Progress", "Blocked", "Help Needed", "Done"]
DEFAULT_START = "To Do"
OBSOLETE_LABEL = "obsolete"
# Statuses that wait on the user: aw puts @user first in the assignees and adds USER_LABEL,
# and takes both off again when the task leaves these statuses (only if aw added them).
USER_STATUSES = ("Unknown", "Help Needed")
USER_HANDLE = "@user"
USER_LABEL = "needs-user"
FIELD_ORDER = [
    "id", "title", "status", "assignee", "created_date", "updated_date",
    "labels", "milestone", "dependencies", "references", "documentation",
    "modified_files", "parent_task_id", "priority", "ordinal",
]
LIST_FIELDS = {"assignee", "labels", "dependencies", "references",
               "documentation", "modified_files"}
SECTION_ORDER = ["DESCRIPTION", "AC", "DOD", "PLAN", "NOTES", "FINAL_SUMMARY", "COMMENTS"]
SECTION_TITLES = {
    "DESCRIPTION": "Description",
    "AC": "Acceptance Criteria",
    "DOD": "Definition of Done",
    "PLAN": "Implementation Plan",
    "NOTES": "Implementation Notes",
    "FINAL_SUMMARY": "Final Summary",
    "COMMENTS": "Comments",
}


class AwError(Exception):
    pass


# --------------------------------------------------------------------------- time


def now_iso():
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# --------------------------------------------------------------------------- yaml subset


def _unquote(v):
    v = v.strip()
    if len(v) >= 2 and v[0] == "'" and v[-1] == "'":
        return v[1:-1].replace("''", "'")
    if len(v) >= 2 and v[0] == '"' and v[-1] == '"':
        return json.loads(v)
    if v == "[]":
        return []
    if v.startswith("[") and v.endswith("]"):
        inner = v[1:-1].strip()
        if not inner:
            return []
        try:
            return json.loads(v)
        except ValueError:
            return [_unquote(x) for x in inner.split(",")]
    if re.fullmatch(r"-?\d+", v):
        return int(v)
    if v in ("true", "false"):
        return v == "true"
    if v in ("null", "~", ""):
        return None
    return v


def parse_yaml_subset(text):
    """Parse the frontmatter subset Backlog.md writes: scalars and lists of scalars."""
    if _yaml is not None:
        data = _yaml.safe_load(text) or {}
        if not isinstance(data, dict):
            raise AwError("frontmatter is not a mapping")
        # Normalise datetimes and dates that PyYAML may have converted.
        for k, v in list(data.items()):
            if isinstance(v, (_dt.datetime, _dt.date)):
                data[k] = v.isoformat()
        return data
    data, key = {}, None
    for raw in text.splitlines():
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        m = re.match(r"^\s+-\s?(.*)$", raw)
        if m and key is not None:
            if not isinstance(data.get(key), list):
                data[key] = []
            data[key].append(_unquote(m.group(1)))
            continue
        m = re.match(r"^([A-Za-z0-9_]+):\s?(.*)$", raw)
        if not m:
            raise AwError("cannot parse frontmatter line: %r" % raw)
        key, val = m.group(1), m.group(2)
        data[key] = [] if val.strip() == "" else _unquote(val)
    return data


_PLAIN_OK = re.compile(r"^[A-Za-z][A-Za-z0-9 _.\-/]*$")


def yaml_scalar(v, force_quote=False):
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, int):
        return str(v)
    if v is None:
        return "null"
    s = str(v)
    if (not force_quote and _PLAIN_OK.match(s) and s not in ("true", "false", "null", "yes", "no")
            and not s.endswith(" ") and ": " not in s):
        return s
    return "'" + s.replace("'", "''") + "'"


def dump_frontmatter(fm):
    keys = [k for k in FIELD_ORDER if k in fm] + [k for k in fm if k not in FIELD_ORDER]
    out = []
    for k in keys:
        v = fm[k]
        if isinstance(v, list):
            if not v:
                out.append("%s: []" % k)
            else:
                out.append("%s:" % k)
                for item in v:
                    out.append("  - %s" % yaml_scalar(item, force_quote=str(item).startswith("@")))
        else:
            out.append("%s: %s" % (k, yaml_scalar(v, force_quote=k.endswith("_date") or k == "date")))
    return "\n".join(out)


# --------------------------------------------------------------------------- files


def atomic_write(path, text):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".aw-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        os.replace(tmp, str(path))
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def split_doc(text):
    m = re.match(r"^---\n(.*?)\n---\n?(.*)$", text, re.S)
    if not m:
        raise AwError("missing frontmatter")
    return parse_yaml_subset(m.group(1)), m.group(2)


def join_doc(fm, body):
    body = body if body.strip() else "\n"
    if not body.startswith("\n"):
        body = "\n" + body
    return "---\n%s\n---\n%s" % (dump_frontmatter(fm), body)


def slugify(title):
    """Filename part, matching Backlog.md 1.57.4 behaviour on probed titles."""
    s = re.sub(r"[/\\]", " ", title)
    s = re.sub(r"[^\w\s.\-]", "", s)
    s = re.sub(r"[\s\-]+", "-", s.strip())
    return s.strip("-") or "untitled"


# --------------------------------------------------------------------------- body sections


def _section_bounds(body, key):
    if key == "AC":
        b, e = "<!-- AC:BEGIN -->", "<!-- AC:END -->"
    elif key == "DOD":
        b, e = "<!-- DOD:BEGIN -->", "<!-- DOD:END -->"
    elif key == "COMMENTS":
        b, e = "<!-- COMMENTS:BEGIN -->", "<!-- COMMENTS:END -->"
    else:
        b, e = "<!-- SECTION:%s:BEGIN -->" % key, "<!-- SECTION:%s:END -->" % key
    i, j = body.find(b), body.find(e)
    if i < 0 and j < 0:
        return None
    if i < 0 or j < 0 or j < i:
        raise AwError("section %s has unpaired markers" % key)
    return i, i + len(b), j, j + len(e)


def get_section(body, key):
    bnd = _section_bounds(body, key)
    if bnd is None:
        return None
    return body[bnd[1]:bnd[2]].strip("\n")


def _new_section(key, content):
    title = SECTION_TITLES[key]
    if key in ("AC", "DOD"):
        return "## %s\n<!-- %s:BEGIN -->\n%s\n<!-- %s:END -->" % (title, key, content, key)
    if key == "COMMENTS":
        return "## %s\n\n<!-- COMMENTS:BEGIN -->\n%s\n<!-- COMMENTS:END -->" % (title, content)
    return "## %s\n\n<!-- SECTION:%s:BEGIN -->\n%s\n<!-- SECTION:%s:END -->" % (title, key, content, key)


def set_section(body, key, content):
    bnd = _section_bounds(body, key)
    if bnd is not None:
        return body[:bnd[1]] + "\n" + content + "\n" + body[bnd[2]:]
    block = _new_section(key, content)
    later = SECTION_ORDER[SECTION_ORDER.index(key) + 1:]
    pos = None
    for k in later:
        b = _section_bounds(body, k)
        if b is not None:
            head = body.rfind("## ", 0, b[0])
            pos = head if head >= 0 else b[0]
            break
    stripped = body.strip("\n")
    if pos is None:
        return "\n" + (stripped + "\n\n" if stripped else "") + block + "\n"
    return body[:pos] + block + "\n\n" + body[pos:]


def ac_items(body, key="AC"):
    txt = get_section(body, key)
    if txt is None:
        return []
    items = []
    for line in txt.splitlines():
        m = re.match(r"^- \[( |x)\] #(\d+) (.*)$", line)
        if m:
            items.append([m.group(1) == "x", m.group(3)])
    return items


def set_ac_items(body, items, key="AC"):
    lines = ["- [%s] #%d %s" % ("x" if done else " ", i + 1, text) for i, (done, text) in enumerate(items)]
    return set_section(body, key, "\n".join(lines))


def add_comment(body, author, text, when):
    if re.search(r"(?m)^---\s*$", text):
        raise AwError("a comment cannot contain a line made only of '---'")
    entry = "author: %s\ncreated: %s\n\n---\n\n%s\n\n---" % (author, when, text.strip())
    current = get_section(body, "COMMENTS")
    new = entry if not current else current + "\n\n" + entry
    return set_section(body, "COMMENTS", new)


# --------------------------------------------------------------------------- workspace


FORMAT1_MESSAGE = ("%s has an older agents workspace (format 1: project-plan.md, task-plan.md, "
                   "agents/*/tasks.md, no backlog/ folder). aw does not write to it, and `aw init` will not create "
                   "a new one on top of it. Preview the one-time conversion with "
                   "`aw migrate <project> --preview <empty folder>`; the project is not changed.")


def read_format(ws_dir):
    """The aw_format number from the YAML header of WORKSPACE.md, or None."""
    path = Path(ws_dir) / "WORKSPACE.md"
    if not path.exists():
        return None
    m = re.match(r"---\s*\n(.*?)\n---\s*(\n|$)", path.read_text(encoding="utf-8"), re.S)
    if not m:
        return None
    v = re.search(r"(?m)^aw_format:\s*(\d+)\s*$", m.group(1))
    return int(v.group(1)) if v else None


def detect_format(root):
    """Classify root/.agents-workspace: none, format1, unmarked, older, current or newer."""
    ws = Path(root) / WS_DIR
    if not ws.is_dir() or not any(ws.iterdir()):
        return "none", None
    if not (ws / BACKLOG_DIR / "config.yml").exists():
        return "format1", 1
    fmt = read_format(ws)
    if fmt is None:
        return "unmarked", None
    if fmt < AW_FORMAT:
        return "older", fmt
    if fmt > AW_FORMAT:
        return "newer", fmt
    return "current", fmt


def format_problem(state, fmt, ws_dir):
    if state == "unmarked":
        return ("%s has no format number (no `aw_format:` header in WORKSPACE.md), so aw does not write to it. "
                "If it is a format %d workspace, add these three lines at the top of WORKSPACE.md: "
                "`---`, `aw_format: %d`, `---`." % (ws_dir, AW_FORMAT, AW_FORMAT))
    if state == "older":
        return ("%s is format %d, older than this aw (format %d). aw does not write to it until it is converted "
                "with `aw migrate`." % (ws_dir, fmt, AW_FORMAT))
    if state == "newer":
        return ("%s is format %d, newer than this aw (format %d). Update aw on this machine (`aw skill --install` "
                "from a newer copy). Reading still works; writing is refused so the files stay valid."
                % (ws_dir, fmt, AW_FORMAT))
    return "%s: unexpected workspace state %s" % (ws_dir, state)


class Workspace:
    def __init__(self, root):
        self.root = Path(root).resolve()
        self.ws = self.root / WS_DIR
        self.bl = self.ws / BACKLOG_DIR
        self.meta = self.ws / ".aw"

    # -- discovery
    @classmethod
    def find(cls, start=None):
        env = os.environ.get("AW_ROOT")
        if env:
            return cls(env)
        p = Path(start or os.getcwd()).resolve()
        for cand in [p] + list(p.parents):
            state, _ = detect_format(cand)
            if state == "format1":
                raise AwError(FORMAT1_MESSAGE % cand)
            if state != "none":
                return cls(cand)
        raise AwError("no %s/%s found here or above; run `aw init`" % (WS_DIR, BACKLOG_DIR))

    def require_writable(self):
        """Refuse writes unless the workspace format is the one this aw writes."""
        state, fmt = detect_format(self.root)
        if state == "current":
            return
        raise AwError(format_problem(state, fmt, self.ws))

    # -- config
    def config(self):
        path = self.bl / "config.yml"
        if not path.exists():
            raise AwError("missing %s" % path)
        return parse_yaml_subset(path.read_text(encoding="utf-8"))

    def statuses(self):
        return list(self.config().get("statuses") or DEFAULT_STATUSES)

    def prefix(self):
        return str(self.config().get("task_prefix") or "task")

    # -- locking
    def lock(self):
        self.meta.mkdir(parents=True, exist_ok=True)
        return _Lock(self.meta / "lock")

    # -- tasks
    def task_dirs(self):
        return [self.bl / "tasks", self.bl / "drafts", self.bl / "archive" / "tasks",
                self.bl / "completed"]

    def task_files(self):
        files = []
        for d in self.task_dirs():
            if d.exists():
                files.extend(sorted(p for p in d.glob("*.md") if p.is_file()))
        return files

    def load_tasks(self):
        tasks = {}
        for p in self.task_files():
            fm, body = split_doc(p.read_text(encoding="utf-8"))
            tasks[str(fm.get("id", "")).upper()] = (p, fm, body)
        return tasks

    def get_task(self, tid):
        tid = normalise_id(tid, self.prefix())
        tasks = self.load_tasks()
        if tid not in tasks:
            raise AwError("no task %s" % tid)
        return tasks[tid]

    def next_id(self, parent=None):
        pre = self.prefix().upper()
        tasks = self.load_tasks()
        if parent:
            parent = normalise_id(parent, self.prefix())
            if parent not in tasks:
                raise AwError("no parent task %s" % parent)
            nums = [int(t.rsplit(".", 1)[1]) for t in tasks
                    if t.startswith(parent + ".") and t[len(parent) + 1:].isdigit()]
            return "%s.%d" % (parent, max(nums, default=0) + 1)
        nums = []
        for t in tasks:
            m = re.match(r"^%s-(\d+)$" % re.escape(pre), t)
            if m:
                nums.append(int(m.group(1)))
        return "%s-%d" % (pre, max(nums, default=0) + 1)

    def task_path(self, tid, title, folder="tasks"):
        return self.bl / folder / ("%s - %s.md" % (tid.lower(), slugify(title)))

    # -- journal
    def journal_path(self, when=None):
        when = when or now_iso()
        return self.ws / "journal" / ("%s.md" % when[:7])

    def journal(self, who, harness, item, change, when=None):
        when = when or now_iso()
        clean = lambda s: re.sub(r"\s+", " ", str(s)).replace("|", "/").strip() or "-"
        line = "%s | %s | %s | %s | %s\n" % (when, clean(who), clean(harness), clean(item), clean(change))
        path = self.journal_path(when)
        path.parent.mkdir(parents=True, exist_ok=True)
        new = not path.exists()
        with open(path, "a", encoding="utf-8", newline="\n") as fh:
            if new:
                fh.write("# Journal %s\n\nOne line per change, append only: time | who | harness | item | change\n\n"
                         % when[:7])
            fh.write(line)
            fh.flush()
            os.fsync(fh.fileno())
        note_host(self)
        return line.rstrip("\n")

    def journal_lines(self):
        jdir = self.ws / "journal"
        lines = []
        if jdir.exists():
            for p in sorted(jdir.glob("*.md")):
                for ln in p.read_text(encoding="utf-8").splitlines():
                    if re.match(r"^\d{4}-\d\d-\d\dT", ln):
                        lines.append(ln)
        return lines

    # -- snapshot of what aw last wrote, to detect direct edits
    def snapshot_path(self):
        return self.meta / "snapshot.json"

    def read_snapshot(self):
        return read_state(self.snapshot_path())

    def snapshot_entry(self, path):
        text = path.read_text(encoding="utf-8")
        fm, body = split_doc(text)
        return {"sha": hashlib.sha256(text.encode("utf-8")).hexdigest(),
                "fields": json.loads(json.dumps(fm, default=str)),
                "body_sha": hashlib.sha256(body.encode("utf-8")).hexdigest()}

    def update_snapshot(self, paths=None):
        snap = self.read_snapshot() if paths is not None else {}
        targets = paths if paths is not None else self.task_files()
        for p in targets:
            rel = str(Path(p).relative_to(self.ws))
            if Path(p).exists():
                snap[rel] = self.snapshot_entry(Path(p))
            else:
                snap.pop(rel, None)
        atomic_write(self.snapshot_path(), json.dumps(snap, indent=1, sort_keys=True))


class _Lock:
    def __init__(self, path):
        self.path = path
        self.fh = None

    def __enter__(self):
        self.fh = open(self.path, "a+")
        try:
            import fcntl
            fcntl.flock(self.fh.fileno(), fcntl.LOCK_EX)
        except ImportError:  # pragma: no cover  (Windows)
            pass
        return self

    def __exit__(self, *exc):
        try:
            import fcntl
            fcntl.flock(self.fh.fileno(), fcntl.LOCK_UN)
        except ImportError:  # pragma: no cover
            pass
        self.fh.close()


def normalise_id(tid, prefix="task"):
    tid = str(tid).strip().upper()
    if re.fullmatch(r"\d+(\.\d+)*", tid):
        tid = "%s-%s" % (prefix.upper(), tid)
    return tid


def actor(args):
    who = getattr(args, "by", None) or os.environ.get("AW_AGENT")
    if not who:
        raise AwError("say who makes the change: --by <agent or user>, or set AW_AGENT")
    harness = getattr(args, "harness", None) or os.environ.get("AW_HARNESS") or "unknown"
    return who.lstrip("@"), harness


# --------------------------------------------------------------------------- record a change


def record(ws, path, fm, body, who, harness, change, comment=None, old_path=None):
    """Write task file + task comment + journal line, under the workspace lock."""
    when = now_iso()
    fm["updated_date"] = when
    note = change if comment is None else "%s. %s" % (change, comment)
    body = add_comment(body, "@" + who, "[%s] %s" % (harness, note), when)
    atomic_write(path, join_doc(fm, body))
    if old_path is not None and Path(old_path) != Path(path) and Path(old_path).exists():
        os.unlink(str(old_path))
    ws.update_snapshot([p for p in (path, old_path) if p is not None])
    return ws.journal(who, harness, fm["id"], change if comment is None else note, when)


# --------------------------------------------------------------------------- commands


def cmd_init(args):
    root = Path(args.root or os.getcwd()).resolve()
    ws = Workspace(root)
    if detect_format(root)[0] == "format1" and not getattr(args, "migrating", False):
        raise AwError(FORMAT1_MESSAGE % root)
    if (ws.bl / "config.yml").exists():
        print("already initialised: %s" % ws.bl)
        return 0
    for d in ["tasks", "drafts", "docs", "decisions", "milestones", "archive/tasks",
              "archive/drafts", "archive/milestones"]:
        (ws.bl / d).mkdir(parents=True, exist_ok=True)
    for d in ["journal", "workflows", "claims", "agents", ".aw"]:
        (ws.ws / d).mkdir(parents=True, exist_ok=True)
    name = args.name or root.name
    statuses = args.statuses.split(",") if args.statuses else DEFAULT_STATUSES
    cfg = [
        "project_name: %s" % json.dumps(name),
        "default_status: %s" % json.dumps(DEFAULT_START if DEFAULT_START in statuses else statuses[0]),
        "statuses: %s" % json.dumps(statuses),
        "labels: []",
        'date_format: "yyyy-mm-dd"',
        "max_column_width: 20",
        "auto_open_browser: true",
        "default_port: 6420",
        'browser_hostname: "127.0.0.1"',
        "remote_operations: false",
        "auto_commit: false",
        "filesystem_only: true",
        "bypass_git_hooks: false",
        "check_active_branches: false",
        "active_branch_days: 30",
        'task_prefix: "task"',
    ]
    atomic_write(ws.bl / "config.yml", "\n".join(cfg) + "\n")
    atomic_write(ws.ws / "WORKSPACE.md", WORKSPACE_MD.format(fmt=AW_FORMAT, bl=BACKLOG_FORMAT_VERSION))
    ws.update_snapshot()
    who = args.by or os.environ.get("AW_AGENT") or "unknown"
    ws.journal(who, args.harness or os.environ.get("AW_HARNESS") or "unknown", "workspace",
               "initialised (format %d)" % AW_FORMAT)
    print("initialised %s" % ws.ws)
    return 0


SKILL_MD = r"""---
name: agents-workspace
description: >-
  Private project record in .agents-workspace/: tasks, docs, decisions and an append-only journal,
  written only through the aw script. Use at the start of any multi-step or multi-session work in a
  project, whenever you create, claim, update or finish a task, when the user changes a task, and
  when resuming work on another machine or in another harness.
license: BSD-3-Clause
compatibility: Needs Python 3.8 or newer (standard library only), on macOS or Linux.
metadata:
  version: "__AW_VERSION__"
  homepage: "https://github.com/mfouesneau/aw"
---

# Agents workspace (format 2)

The workspace is the project's record of work. It lives in `.agents-workspace/` at the project root,
is private (never committed or linked from project files unless the user asks), and must let any agent,
in any harness, on any machine, pick up the work from the files alone.

```mermaid
flowchart LR
  A[Agent or user] -->|aw command| W[aw]
  W --> T[task file]
  W --> C[task comment]
  W --> J[journal line]
  B[Backlog.md board or a direct edit] -.->|noticed by aw round / aw check| J
```

## The tool

Run the script next to this file: `python3 <this skill's folder>/scripts/aw.py <command>`.
Every write needs who and where: `--by <your agent id, or user>` and `--harness <opencode | claude-code | hermes | oh-my-pi | openchamber>`
(or set `AW_AGENT` and `AW_HARNESS` once).

| Command | Use |
|---|---|
| `aw round --by <id>` | Start of every session or round: records direct edits, shows what changed since your last round |
| `aw list --open` / `aw show <task>` | Open tasks / one task with its comments; `aw list --label <l>`, `--parent <task>` (its subtasks), `--json` |
| `aw new "<title>" -a <owner> --ac "<criterion>" [-p <parent>] [--dep <ids>]` | Create a task |
| `aw set <task> -s "<status>" [-m "<why>"]` | Change status, owner (`-a`), title, labels, dependencies, acceptance (`--check-ac N`), notes (`--append-notes`), summary (`--summary`) |
| `aw comment <task> '<text>'` / `aw comment <task> --file <path>` | Progress, findings, questions on a task |
| `aw obsolete <task> --reason "<why>"` | Drop a task: keeps its history and reason, moves it to the archive |
| `aw archive [--older-than DAYS] [--all] [--dry-run]` | Move Done tasks off the board (default: unchanged for 30 days), a task only with its parent and subtasks; history kept |
| `aw doc "<title>" --file <draft>` / `aw doc <doc-id> --file <draft> -m "<why>"` | Create / revise a project doc (designs, plans) |
| `aw decision "<title>" --text "<decision>"` / `aw decision <id> --status accepted` | Create / update a decision |
| `aw check` | Validate all files and look for sync conflicts; exit 1 on problems |
| `aw renumber <id> --file <file>` | Give one of two files that share an ID (made on two machines) a new ID |
| `aw journal --task <task>` | History of one task |

Each write creates the task change, a comment on the task and one journal line together.

Text for aw (comments, `-d` descriptions, `-m`) goes in single quotes: nothing inside is substituted, so Markdown
code spans and `$` are safe and line breaks are kept (an apostrophe is `'\''`). Backticks or `$` inside double
quotes are run by the shell. Long text: write it to a file in your own folder and pass `aw comment <task> --file
<path>`, or `--description-file <path>` with `aw new` and `aw set`.

## Rules

1. **Change tasks only through aw.** Never edit task files or the journal by hand. The user may edit
   on the Backlog.md board; `aw round` records those edits. Only when aw cannot run at all (not installed,
   or failing) may you edit a workspace file directly (a task, a doc, a decision), at the path and with the file
   name aw would use: say so to the user, change only what is needed, and the next `aw round` records it.
2. **Start with `aw round`.** Before acting, read what changed since your last round, including the user's changes.
3. **Claim before working:** `aw set <task> -a <you> -s "In Progress"`. Do not change a task another agent
   has in progress; comment on it instead.
4. **Done means checked:** tick each acceptance criterion (`--check-ac`), write `--summary` (what was done,
   commits, files), then set the final status.
5. **User changes count the same.** When the user adds or changes a task through the harness (its to-do list,
   board, or by asking you), record it with `--by user`.
6. **Harness to-do lists are views.** Put only the aw tasks you work on in this session into the harness list,
   task ID first (`TASK-12 Fit the curve`); the full board is `aw board` (the user's `/tasks`). Apply every change made in that list back through aw before the round ends and
   before the session ends. The files win on any conflict.
7. **Diagrams for structure.** In plans, designs and reports, show flows, architectures, dependencies and
   comparisons as diagrams: Mermaid in Markdown by default, something richer (SVG, Graphviz, TikZ) only when
   Mermaid cannot draw it. Load the `diagrams` skill when you have it.
8. **Designs, plans and decisions are workspace docs.** Write a draft in your own folder, then
   `aw doc "<title>" --file <draft>`; revise with `aw doc <doc-id> --file <draft> -m "<why>"`. A choice that should
   last is `aw decision`. A plan's steps are aw tasks.
9. **Statuses:** Unknown (imported, state not recorded: ask the user), To Do, In Progress,
   Blocked (waiting on a task or something outside), Help Needed (waiting on the user), Done (finished and
   checked). A dropped task is not a status: use `aw obsolete` with a reason.
   Unknown and Help Needed put `@user` first in the assignees with the label `needs-user`; aw does this and
   undoes it when the task moves on. `aw list --owner user` is the user's inbox. If the user is the blocker,
   use Help Needed, not Blocked.
10. **Scratch notes** go in `agents/<your id>/notes.md`. Nothing there may be needed to resume.
11. **Hand off before you stop** (and whenever the user runs `/hand-off`): run `aw handoff --by <you> --harness
    <harness>` and follow its steps, so the workspace alone says where every task stands and what comes next.
12. **Sync conflicts are the user's call.** When aw reports sync conflicts (conflict copies, git markers or one
    ID on two files, after the workspace was copied or synced between machines), aw refuses writes. Show the
    user `aw check` and its fixes; do not merge or delete files yourself unless they ask. When the session
    says the workspace was last written on another machine, mention it before you change tasks.

## Harness: Claude Code

- With the aw hooks installed, the session starts with "This project has an agents workspace": the hook
  already ran `aw round` for you. Without that line, run `aw round --by <you> --harness claude-code` first.
- Your task list (TaskCreate/TaskUpdate) holds only the aw tasks you work on in this session, subject starting
  with the ID: `TASK-12 Fit the curve`. Small private steps without an ID are fine; they never reach aw.
- Setting an item in_progress sets the aw task In Progress (the hook does it). Marking an item completed is
  refused until aw records the task as Done: tick its criteria, write the summary, `aw set ... -s Done`, then
  complete the item.
- Changes the user asks for in chat: record them with `--by user --harness claude-code`.
- You appear in the journal as `claude`, or as the value of `AW_AGENT` when it is set. A subagent appears under
  its own name (its agent type), and should pass that name as `--by` in its own aw commands.

## Harness: opencode (and OpenChamber)

- With the aw plugin loaded, the system prompt carries the workspace summary ("This project has an agents
  workspace"): the plugin already ran `aw round` for you. Without it, run `aw round --by <you> --harness opencode`.
- Your todo list (todowrite) holds only the aw tasks you work on, content starting with the ID:
  `TASK-12 Fit the curve`. Other todos are fine; they never reach aw.
- Setting a todo in_progress sets the aw task In Progress. Marking one completed is refused until aw records
  the task as Done: criteria, summary, `aw set ... -s Done`, then complete the todo.
- Use your agent name as `--by` (the plugin does the same). Changes the user asks for: `--by user --harness opencode`.

## Harness: oh-my-pi (omp)

- With the aw extension and `todo.backend: aw`, the footer shows the aw line and the system prompt carries the
  workspace summary: the extension already ran `aw round`. Without it, run `aw round --by <you> --harness omp`.
- Your todo list holds only the aw tasks you work on, task text starting with the ID (`TASK-12 Fit the curve`).
  Starting one sets the aw task In Progress; marking one done is refused until aw records it as Done.
- The user's own `/todo` edits are recorded for them: done sets Done in aw (by user); drop adds a comment.
- `/tasks` shows the board without a model call; `/tasks browser` opens the web board.

## Layout

```
.agents-workspace/
  WORKSPACE.md      format version and how to resume
  backlog/          Backlog.md format (1.57.4): config.yml, tasks/, docs/, decisions/, drafts/, archive/
  journal/          YYYY-MM.md, one line per change: time | who | harness | item | change
  workflows/        team writing runs
  claims/           claims lists for fact-checking
  agents/<id>/      scratch notes
```

`aw backlog <args>` runs Backlog.md from the right folder. `aw board browser` starts its web board in the background (this machine only); `aw board stop` stops it.

## Older workspaces

aw checks the workspace format on every command. If it reports an older setup (format 1: no `backlog/`
folder), an unmarked workspace, or a format newer than itself, it refuses to write. Do not work around this
and do not convert anything yourself: tell the user what aw said.
"""
SKILL_MD = SKILL_MD.replace("__AW_VERSION__", AW_VERSION)


WORKSPACE_MD = """---
aw_format: {fmt}
backlog_format: {bl}
---

# Agents workspace

format: {fmt} (aw refuses to write when this does not match its own format)
task file format: Backlog.md {bl}

This folder is private: it is not committed with the project. Copy it, or commit it by hand, to move it.

## Resume on any machine

1. `aw round --by <you>`: records direct edits, then shows what changed since your last round.
2. `aw list --open`: open tasks.
3. `aw show <task>`: one task, with its comments.

## Record every change with aw

`aw new`, `aw set`, `aw comment`. Each writes the task file, a task comment and a journal line together.

## Layout

- `backlog/`: tasks, docs, decisions (Backlog.md format; `aw backlog browser` shows a board)
- `journal/`: one line per change, append only
- `workflows/`, `claims/`: team writing runs and claims lists
- `agents/<id>/notes.md`: agent scratch notes, never needed to resume
"""


def cmd_skill(args):
    """Print the agents-workspace SKILL.md, or install it with a copy of this script."""
    if not args.install:
        sys.stdout.write(SKILL_MD)
        return 0
    target = Path(os.path.expanduser(args.install)).resolve() / "agents-workspace"
    skill_path = target / "SKILL.md"
    script_path = target / "scripts" / "aw.py"
    for p in (skill_path, script_path):
        if p.exists() and not args.force:
            raise AwError("%s exists; add --force to replace it" % p)
    atomic_write(skill_path, SKILL_MD)
    me = Path(__file__).resolve()
    if me != script_path:
        atomic_write(script_path, me.read_text(encoding="utf-8"))
    os.chmod(str(script_path), 0o755)
    print("installed %s" % skill_path)
    print("installed %s" % script_path)
    return 0


VERSION_TAG = "aw-version: "


def installed_version(path):
    """aw version recorded in an installed file (aw-version tag, or AW_VERSION in an aw.py), or None."""
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    m = re.search(r"aw-version: ([0-9][\w.+-]*)", text) or re.search(r'^AW_VERSION = "([^"]+)"', text, re.M)
    return m.group(1) if m else None


def _change_word(path, default):
    """'updated from X to Y' when an older aw wrote the file, else `default`."""
    old = installed_version(path) if Path(path).exists() else None
    if old and old != AW_VERSION:
        return "updated from %s to %s" % (old, AW_VERSION)
    return default


def _is_aw_skill(folder):
    f = Path(folder) / "SKILL.md"
    return f.exists() and "name: agents-workspace" in f.read_text(encoding="utf-8", errors="replace")


AW_COMMAND_MARK = "# aw command, written by `aw install command`"
AW_REPO = "mfouesneau/aw"


def claude_plugin_enabled(settings):
    """True when Claude Code's settings enable the aw plugin (enabledPlugins "aw@<marketplace>": true)."""
    try:
        cfg = json.loads(Path(settings).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return any(k.split("@")[0] == "aw" and v for k, v in (cfg.get("enabledPlugins") or {}).items())


def install_command(args):
    """Write an `aw` script in --path that runs this aw.py with all arguments."""
    if not args.path:
        raise AwError("say where to put the command: aw install command --path DIR (a folder on your PATH)")
    folder = Path(os.path.expanduser(args.path))
    if not folder.is_dir():
        raise AwError("%s is not a folder" % folder)
    me = Path(__file__).resolve()
    target = folder / "aw"
    text = "#!/bin/sh\n%s (%s%s)\nexec python3 \"%s\" \"$@\"\n" % (AW_COMMAND_MARK, VERSION_TAG, AW_VERSION, me)
    if target.is_symlink():
        if not os.path.realpath(target).endswith("aw.py"):
            raise AwError("%s is a link to something else; remove it first; nothing changed" % target)
        what = "replaced the old link %s with the aw command" % target
    elif target.exists():
        current = target.read_text(encoding="utf-8", errors="replace")
        if AW_COMMAND_MARK not in current:
            raise AwError("%s exists and was not written by aw; nothing changed" % target)
        if current == text:
            print("already installed: %s runs %s" % (target, me))
            return 0
        what = "%s %s: runs %s" % (_change_word(target, "updated"), target, me)
    else:
        what = "wrote %s: runs %s" % (target, me)
    if args.dry_run:
        print("would do: " + what)
        return 0
    if target.is_symlink():
        target.unlink()
    atomic_write(target, text)
    os.chmod(str(target), 0o755)
    print(what)
    if str(folder.resolve()) not in [str(Path(p).resolve()) for p in os.environ.get("PATH", "").split(os.pathsep) if p]:
        print("%s is not on your PATH. Add this line to ~/.zshrc (or ~/.bashrc), then open a new terminal:" % folder)
        print('  export PATH="%s:$PATH"' % folder)
    return 0


def cmd_install(args):
    """Install aw for this user: the skill in ~/.agents/skills and a Claude Code link; `install command` adds aw."""
    if args.what == "command":
        return install_command(args)
    home = Path(os.path.expanduser(args.home or "~"))
    target = home / ".agents" / "skills" / "agents-workspace"
    if target.is_symlink() and _is_aw_skill(target):
        target = Path(os.path.realpath(target))  # a link made by another installer (npx skills): update what it points at
    script = target / "scripts" / "aw.py"
    stamp = _dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    plan = []  # (description, action)
    me = Path(__file__).resolve()

    # the one real copy
    if target.is_symlink() or (target.exists() and not _is_aw_skill(target)):
        raise AwError("%s exists and is not an aw skill folder; nothing changed" % target)
    same = script.exists() and me == script.resolve() or (
        script.exists() and script.read_bytes() == me.read_bytes() and
        (target / "SKILL.md").exists() and (target / "SKILL.md").read_text(encoding="utf-8") == SKILL_MD)
    if not same:
        def put():
            atomic_write(target / "SKILL.md", SKILL_MD)
            if me != script.resolve() if script.exists() else True:
                atomic_write(script, me.read_text(encoding="utf-8"))
            os.chmod(str(script), 0o755)
        plan.append(("aw %s in %s (%s)" % (AW_VERSION, target, _change_word(script, "new")), put))

    # Claude Code: a link, only when Claude Code is there and the aw plugin is not (it brings the skill itself)
    claude = home / ".claude"
    plugin = claude.is_dir() and claude_plugin_enabled(claude / "settings.json")
    if plugin:
        link = claude / "skills" / "agents-workspace"
        if link.is_symlink() and _is_aw_skill(link):
            plan.append(("removed the Claude Code link %s: the aw plugin brings the skill" % link,
                         lambda link=link: link.unlink()))
    elif claude.is_dir():
        link = claude / "skills" / "agents-workspace"
        if link.is_symlink():
            if Path(os.path.realpath(link)) != target.resolve() if target.exists() else True:
                def relink(link=link):
                    link.unlink()
                    link.symlink_to(target, target_is_directory=True)
                plan.append(("Claude Code link %s -> %s" % (link, target), relink))
        elif link.exists():
            if not _is_aw_skill(link):
                raise AwError("%s exists and is not aw's skill; move it away first; nothing changed" % link)
            aside = home / ".agents" / "backup" / ("agents-workspace-from-claude-" + stamp)
            def move(link=link, aside=aside):
                aside.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(link), str(aside))
                link.symlink_to(target, target_is_directory=True)
            plan.append(("moved the old copy %s to %s; link in its place" % (link, aside), move))
        else:
            def mklink(link=link):
                link.parent.mkdir(parents=True, exist_ok=True)
                link.symlink_to(target, target_is_directory=True)
            plan.append(("Claude Code link %s -> %s" % (link, target), mklink))

    if args.dry_run:
        print("would do:" if plan else "already installed; nothing to do")
        for d, _ in plan:
            print("  " + d)
    else:
        for d, act in plan:
            act()
            print("  " + d)
        print("aw %s is installed in %s" % (AW_VERSION, target) if plan else "aw %s already installed; nothing changed" % AW_VERSION)

    # what to do next
    if not shutil.which("aw"):
        print("\nTo get an `aw` command: aw install command --path <a folder on your PATH>  (e.g. ~/.local/bin)")
        print("  run it as: python3 %s install command --path DIR" % script)
    found = []
    if claude.is_dir():
        found.append(("Claude Code", "aw hook claude-code install" + (" (the aw plugin is on: this only adds the "
                                                                       "task-list switch)" if plugin else "")))
    if (home / ".config" / "opencode").is_dir():
        found.append(("opencode / OpenChamber", "aw hook opencode install"))
    if (home / ".omp").is_dir():
        found.append(("oh-my-pi", "aw hook omp install"))
    if found:
        print("\nHarnesses found; connect each one you use (each makes a backup and is safe to re-run):")
        for name, c in found:
            print("  %-24s %s" % (name, c))
    if claude.is_dir() and not plugin:
        print("\nClaude Code can also take aw as a plugin (hooks, commands and skill in one, no settings edit):\n"
              "  /plugin marketplace add %s\n  /plugin install aw@aw" % AW_REPO)
    if (home / ".hermes").is_dir():
        print("\nHermes: add the shared skills folder to ~/.hermes/config.yaml:\n  skills:\n    external_dirs:\n"
              "      - ~/.agents/skills")
    return 0


def cmd_new(args):
    ws = Workspace.find()
    who, harness = actor(args)
    with ws.lock():
        statuses = ws.statuses()
        status = args.status or ws.config().get("default_status") or statuses[0]
        if status not in statuses:
            raise AwError("status %r is not one of %s" % (status, statuses))
        tid = ws.next_id(args.parent)
        tasks = ws.load_tasks()
        deps = [normalise_id(d, ws.prefix()) for d in split_list(args.dep)]
        for d in deps:
            if d not in tasks:
                raise AwError("dependency %s does not exist" % d)
        ordinals = [int(fm.get("ordinal") or 0) for _, fm, _ in tasks.values()]
        when = now_iso()
        fm = {"id": tid, "title": args.title, "status": status,
              "assignee": ["@" + a.lstrip("@") for a in split_list(args.assignee)],
              "created_date": when, "labels": split_list(args.labels), "dependencies": deps}
        if args.ref:
            fm["references"] = args.ref
        if args.parent:
            fm["parent_task_id"] = normalise_id(args.parent, ws.prefix())
        if args.priority:
            fm["priority"] = args.priority.lower()
        fm["ordinal"] = max(ordinals, default=0) + 1000
        body = "\n"
        if args.description:
            body = set_section(body, "DESCRIPTION", args.description)
        if args.ac:
            body = set_ac_items(body, [[False, a] for a in args.ac])
        if args.notes:
            body = set_section(body, "NOTES", args.notes)
        change = "created: %s (status %s)" % (args.title, status)
        routed = route_to_user(fm)
        if routed:
            change += "; " + routed
        path = ws.task_path(tid, args.title)
        line = record(ws, path, fm, body, who, harness, change)
    print(tid)
    print(line, file=sys.stderr)
    return 0


def route_to_user(fm, explicit_assignee=False):
    """Apply the user inbox rule to fm in place. Return a change text, or None.

    Entering Unknown or Help Needed adds @user as first assignee plus the needs-user label.
    Leaving them removes both, but only when the label shows aw added @user.
    An explicit --assignee in the same call wins over the automatic change."""
    status = fm.get("status")
    assignees = list(fm.get("assignee") or [])
    labels = list(fm.get("labels") or [])
    if status in USER_STATUSES:
        if USER_HANDLE in assignees or explicit_assignee:
            return None
        fm["assignee"] = [USER_HANDLE] + assignees
        fm["labels"] = labels + [USER_LABEL]
        return "assigned to user (status %s)" % status
    if USER_LABEL not in labels:
        return None
    fm["labels"] = [l for l in labels if l != USER_LABEL]
    if explicit_assignee or USER_HANDLE not in assignees:
        return "label %s removed" % USER_LABEL
    fm["assignee"] = [a for a in assignees if a != USER_HANDLE]
    return "user unassigned (status %s)" % status


def split_list(v):
    if not v:
        return []
    out = []
    for item in (v if isinstance(v, list) else [v]):
        out.extend(x.strip() for x in str(item).split(",") if x.strip())
    return out


def cmd_set(args):
    ws = Workspace.find()
    who, harness = actor(args)
    with ws.lock():
        path, fm, body = ws.get_task(args.task)
        changes = []
        old_path = None
        if args.status:
            if args.status.lower() == "obsolete" and "Obsolete" not in ws.statuses():
                raise AwError("use `aw obsolete <task> --reason ...`: obsolete tasks go to the archive")
            if args.status not in ws.statuses():
                raise AwError("status %r is not one of %s" % (args.status, ws.statuses()))
            if args.status != fm.get("status"):
                changes.append("status: %s -> %s" % (fm.get("status"), args.status))
                fm["status"] = args.status
        if args.title and args.title != fm.get("title"):
            changes.append("title: %s -> %s" % (fm.get("title"), args.title))
            fm["title"] = args.title
            new_path = path.parent / ("%s - %s.md" % (str(fm["id"]).lower(), slugify(args.title)))
            if new_path != path:
                old_path, path = path, new_path
        if args.assignee is not None:
            new = ["@" + a.lstrip("@") for a in split_list(args.assignee)]
            changes.append("assignee: %s -> %s" % (",".join(fm.get("assignee") or []) or "none",
                                                   ",".join(new) or "none"))
            fm["assignee"] = new
        if args.priority:
            changes.append("priority: %s -> %s" % (fm.get("priority", "none"), args.priority.lower()))
            fm["priority"] = args.priority.lower()
        if args.add_label:
            labels = list(fm.get("labels") or [])
            for l in split_list(args.add_label):
                if l not in labels:
                    labels.append(l)
            changes.append("labels added: %s" % ",".join(split_list(args.add_label)))
            fm["labels"] = labels
        if args.remove_label:
            gone = set(split_list(args.remove_label))
            fm["labels"] = [l for l in (fm.get("labels") or []) if l not in gone]
            changes.append("labels removed: %s" % ",".join(sorted(gone)))
        if args.dep is not None:
            tasks = ws.load_tasks()
            deps = [normalise_id(d, ws.prefix()) for d in split_list(args.dep)]
            for d in deps:
                if d not in tasks:
                    raise AwError("dependency %s does not exist" % d)
            changes.append("dependencies: %s" % (",".join(deps) or "none"))
            fm["dependencies"] = deps
        if args.add_ac:
            items = ac_items(body)
            items.extend([False, a] for a in args.add_ac)
            body = set_ac_items(body, items)
            changes.append("acceptance added: %s" % "; ".join(args.add_ac))
        for flag, value in (("check", True), ("uncheck", False)):
            for n in getattr(args, flag + "_ac") or []:
                items = ac_items(body)
                if not 1 <= n <= len(items):
                    raise AwError("no acceptance criterion #%d" % n)
                items[n - 1][0] = value
                body = set_ac_items(body, items)
                changes.append("acceptance #%d %s" % (n, "done" if value else "reopened"))
        if args.description is not None:
            body = set_section(body, "DESCRIPTION", args.description)
            changes.append("description updated")
        if args.plan is not None:
            body = set_section(body, "PLAN", args.plan)
            changes.append("plan updated")
        if args.append_notes:
            cur = get_section(body, "NOTES") or ""
            body = set_section(body, "NOTES", (cur + "\n\n" if cur else "") + args.append_notes)
            changes.append("notes appended")
        if args.summary is not None:
            body = set_section(body, "FINAL_SUMMARY", args.summary)
            changes.append("final summary set")
        if not changes:
            raise AwError("nothing to change")
        routed = route_to_user(fm, explicit_assignee=args.assignee is not None)
        if routed:
            changes.append(routed)
        line = record(ws, path, fm, body, who, harness, "; ".join(changes), args.message, old_path)
    print(line)
    return 0


def cmd_obsolete(args):
    """Drop a task: keep its file, history and reason, move it to the archive (off the board)."""
    ws = Workspace.find()
    who, harness = actor(args)
    if not args.reason or not args.reason.strip():
        raise AwError("say why the task is obsolete: --reason \"...\"")
    with ws.lock():
        path, fm, body = ws.get_task(args.task)
        if "archive" in path.parts:
            raise AwError("%s is already archived" % fm["id"])
        tasks = ws.load_tasks()
        final = ws.statuses()[-1]
        waiting = [t for t, (p, f, _) in tasks.items()
                   if fm["id"] in [str(d).upper() for d in (f.get("dependencies") or [])]
                   and f.get("status") != final and "archive" not in p.parts]
        labels = list(fm.get("labels") or [])
        if OBSOLETE_LABEL not in labels:
            labels.append(OBSOLETE_LABEL)
        fm["labels"] = labels
        prev = get_section(body, "FINAL_SUMMARY")
        body = set_section(body, "FINAL_SUMMARY",
                           ((prev + "\n\n") if prev else "") + "Obsolete: %s" % args.reason.strip())
        new_path = ws.bl / "archive" / "tasks" / path.name
        change = "obsoleted (was %s), moved to archive: %s" % (fm.get("status"), args.reason.strip())
        line = record(ws, new_path, fm, body, who, harness, change, None, old_path=path)
    print(line)
    for t in waiting:
        print("WARNING %s depends on %s, which is now obsolete" % (t, fm["id"]))
    return 0


def cmd_archive(args):
    """Move Done tasks off the board to the archive, a family at a time: a task goes only with its parent and its
    subtasks, once every one of them still on the board is Done and (by default) unchanged for 30 days."""
    ws = Workspace.find()
    who, harness = actor(args)
    final = ws.statuses()[-1]
    cutoff = None if args.all else _dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(days=args.older_than)
    with ws.lock():
        tasks = ws.load_tasks()
        on_board = {tid: v for tid, v in tasks.items() if "archive" not in v[0].parts}

        def root(tid):
            seen = set()
            while tid not in seen:
                seen.add(tid)
                par = str((tasks.get(tid, (None, {}, None))[1]).get("parent_task_id") or "").upper()
                if not par or par not in tasks:
                    return tid
                tid = par
            return tid

        def ready(fm):
            if fm.get("status") != final:
                return False
            when = _parse_when(fm.get("updated_date") or fm.get("created_date"))
            return cutoff is None or (when is not None and when <= cutoff)

        families = {}
        for tid in on_board:
            families.setdefault(root(tid), []).append(tid)
        moved, held = [], 0
        for fam in sorted(families.values(), key=lambda f: _id_key(min(f, key=_id_key))):
            members = sorted(fam, key=_id_key)
            if not all(ready(on_board[t][1]) for t in members):
                held += sum(1 for t in members if ready(on_board[t][1]))
                continue
            for tid in members:
                path, fm, body = on_board[tid]
                moved.append(tid)
                if args.dry_run:
                    print("would archive %s %s (Done, last changed %s)" % (tid, fm.get("title", ""),
                                                                          str(fm.get("updated_date", "?"))[:10]))
                    continue
                new_path = ws.bl / "archive" / "tasks" / path.name
                print(record(ws, new_path, fm, body, who, harness,
                             "archived (Done, last changed %s)" % str(fm.get("updated_date", "?"))[:10], None,
                             old_path=path))
    if not moved:
        print("nothing to archive" + ("" if args.all else " (no Done task unchanged for %d days)" % args.older_than))
    if held:
        print("%d Done task%s kept: their parent or a subtask is not ready yet (a family is archived together)"
              % (held, "" if held == 1 else "s"))
    return 0


def _parse_when(value):
    try:
        s = str(value).replace("Z", "+00:00")
        d = _dt.datetime.fromisoformat(s)
        return d if d.tzinfo else d.replace(tzinfo=_dt.timezone.utc)
    except (TypeError, ValueError):
        return None


def cmd_comment(args):
    ws = Workspace.find()
    who, harness = actor(args)
    with ws.lock():
        path, fm, body = ws.get_task(args.task)
        when = now_iso()
        fm["updated_date"] = when
        body = add_comment(body, "@" + who, "[%s] %s" % (harness, args.text), when)
        atomic_write(path, join_doc(fm, body))
        ws.update_snapshot([path])
        line = ws.journal(who, harness, fm["id"], "comment: %s" % args.text, when)
    print(line)
    return 0


def cmd_show(args):
    ws = Workspace.find()
    path, fm, body = ws.get_task(args.task)
    print(path.read_text(encoding="utf-8"))
    return 0


def _row(fm):
    who = ",".join(fm.get("assignee") or []) or "unassigned"
    deps = ",".join(fm.get("dependencies") or [])
    return "%-10s %-12s %-14s %s%s" % (fm.get("id"), fm.get("status"), who, fm.get("title"),
                                       ("  (needs %s)" % deps) if deps else "")


def cmd_list(args):
    ws = Workspace.find()
    final = ws.statuses()[-1]
    rows = []
    for tid, (p, fm, body) in sorted(ws.load_tasks().items(), key=lambda kv: _id_key(kv[0])):
        if "archive" in p.parts:
            continue
        if args.open and fm.get("status") == final:
            continue
        if args.status and fm.get("status") != args.status:
            continue
        if args.owner and ("@" + args.owner.lstrip("@")) not in (fm.get("assignee") or []):
            continue
        if args.label and args.label not in [str(x) for x in (fm.get("labels") or [])]:
            continue
        if args.parent and str(fm.get("parent_task_id") or "").upper() != normalise_id(args.parent, ws.prefix()):
            continue
        rows.append(fm)
    if args.json:
        print(json.dumps(rows, indent=1, default=str))
    else:
        for fm in rows:
            print(_row(fm))
    return 0


def _id_key(tid):
    return [int(x) if x.isdigit() else x for x in re.split(r"[-.]", tid)]


def _port_open(host, port):
    import socket
    try:
        with socket.create_connection((host, port), timeout=0.3):
            return True
    except OSError:
        return False


def board_browser(ws, stop=False):
    """Start Backlog.md's web board in the background (localhost only), or stop it."""
    import signal
    import time
    import webbrowser
    pidfile = ws.meta / "browser.pid"
    if stop:
        if not pidfile.exists():
            print("aw: no board started by aw is running")
            return 0
        pid = int(pidfile.read_text().strip() or 0)
        try:
            os.killpg(pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError, OSError):
            pass
        pidfile.unlink()
        print("aw: board stopped")
        return 0
    cfg = ws.config()
    host = "127.0.0.1"
    port = int(cfg.get("default_port") or 6420)
    url = "http://%s:%d" % (host, port)
    if _port_open(host, port):
        webbrowser.open(url)
        print("aw: the board is already running at %s (opened it). Stop it with /tasks stop" % url)
        return 0
    exe = shutil.which("backlog")
    if not exe:
        raise AwError("Backlog.md is not installed (`npm i -g backlog.md`); /tasks without arguments still works")
    ws.meta.mkdir(parents=True, exist_ok=True)
    logf = open(ws.meta / "browser.log", "ab")
    proc = subprocess.Popen([exe, "browser", "--port", str(port), "--host", host, "--no-open"], cwd=str(ws.ws),
                            stdin=subprocess.DEVNULL, stdout=logf, stderr=logf, start_new_session=True)
    pidfile.write_text(str(proc.pid))
    for _ in range(50):
        if _port_open(host, port):
            webbrowser.open(url)
            print("aw: board running at %s (Backlog.md, this machine only). Stop it with /tasks stop" % url)
            return 0
        if proc.poll() is not None:
            break
        time.sleep(0.2)
    tail = (ws.meta / "browser.log").read_text(errors="replace").strip().splitlines()[-5:]
    raise AwError("the board did not start; last lines of %s:\n%s" % (ws.meta / "browser.log", "\n".join(tail)))


def cmd_board(args):
    """Markdown board: summary line, the user's inbox first, then each open status; Done only counted."""
    ws = Workspace.find()
    if args.view in ("browser", "stop"):
        return board_browser(ws, stop=args.view == "stop")
    tasks = ws.load_tasks()
    final = ws.statuses()[-1]
    live = {tid: fm for tid, (p, fm, _) in tasks.items() if "archive" not in p.parts}
    order = sorted(live, key=_id_key)

    def row(tid):
        fm = live[tid]
        who = ",".join(fm.get("assignee") or []) or "unassigned"
        return "- %s %s (%s)" % (tid, fm.get("title"), who)

    out = ["# Board: %s" % ws.root.name, "", status_line(ws), ""]
    inbox = [t for t in order if live[t].get("status") != final and USER_HANDLE in (live[t].get("assignee") or [])]
    if inbox:
        out += ["## Waiting on you (%d)" % len(inbox), ""]
        out += ["- %s %s (%s)" % (t, live[t].get("title"), live[t].get("status")) for t in inbox] + [""]
    for st in ws.statuses():
        ids = [t for t in order if live[t].get("status") == st]
        if st == final and not args.done:
            out += ["## %s (%d, hidden; aw board --done to list)" % (st, len(ids)), ""]
            continue
        if not ids:
            continue
        out += ["## %s (%d)" % (st, len(ids)), ""] + [row(t) for t in ids] + [""]
    print("\n".join(out).rstrip() + "\n")
    return 0


def cmd_journal(args):
    ws = Workspace.find()
    lines = ws.journal_lines()
    if args.task:
        tid = normalise_id(args.task, ws.prefix())
        lines = [l for l in lines if l.split(" | ")[3].strip().upper() == tid]
    for l in lines[-args.tail:] if args.tail else lines:
        print(l)
    return 0


# --------------------------------------------------------------------------- check and rounds


def validate(ws):
    problems = []
    statuses = ws.statuses()
    seen = {}
    try:
        files = ws.task_files()
    except Exception as e:  # pragma: no cover
        return ["cannot list tasks: %s" % e]
    parsed = {}
    for p in files:
        rel = p.relative_to(ws.ws)
        try:
            fm, body = split_doc(p.read_text(encoding="utf-8"))
        except Exception as e:
            problems.append("%s: %s" % (rel, e))
            continue
        tid = str(fm.get("id", "")).upper()
        for key in ("id", "title", "status"):
            if not fm.get(key):
                problems.append("%s: missing %s" % (rel, key))
        if tid in seen:
            problems.append("%s: id %s also used by %s" % (rel, tid, seen[tid]))
        seen[tid] = rel
        if tid and not p.name.lower().startswith(tid.lower() + " - "):
            problems.append("%s: file name does not start with %s" % (rel, tid.lower()))
        if fm.get("status") and fm["status"] not in statuses:
            problems.append("%s: status %r not in config %s" % (rel, fm["status"], statuses))
        for key in LIST_FIELDS:
            if key in fm and not isinstance(fm[key], list):
                problems.append("%s: %s should be a list" % (rel, key))
        for key in ("DESCRIPTION", "AC", "DOD", "PLAN", "NOTES", "FINAL_SUMMARY", "COMMENTS"):
            try:
                _section_bounds(body, key)
            except AwError as e:
                problems.append("%s: %s" % (rel, e))
        parsed[tid] = fm
    for tid, fm in parsed.items():
        for d in fm.get("dependencies") or []:
            if str(d).upper() not in parsed:
                problems.append("%s: dependency %s does not exist" % (tid, d))
        par = fm.get("parent_task_id")
        if par and str(par).upper() not in parsed:
            problems.append("%s: parent %s does not exist" % (tid, par))
    # dependency cycles
    graph = {t: [str(d).upper() for d in (fm.get("dependencies") or [])] for t, fm in parsed.items()}
    state = {}

    def visit(n, stack):
        state[n] = 1
        for m in graph.get(n, []):
            if state.get(m) == 1:
                problems.append("dependency cycle: %s" % " -> ".join(stack + [n, m]))
            elif m in graph and state.get(m) is None:
                visit(m, stack + [n])
        state[n] = 2

    for n in graph:
        if state.get(n) is None:
            visit(n, [])
    for ln in ws.journal_lines():
        if len(ln.split(" | ")) != 5:
            problems.append("journal line malformed: %s" % ln)
    return problems


def direct_edits(ws):
    """Compare task files with what aw last wrote. Returns (path, item, change) tuples."""
    snap = ws.read_snapshot()
    found = []
    current = {}
    for p in ws.task_files():
        current[str(p.relative_to(ws.ws))] = p
    for rel, p in current.items():
        old = snap.get(rel)
        try:
            entry = ws.snapshot_entry(p)
        except AwError as e:
            found.append((p, rel, "unreadable after a direct edit: %s" % e))
            continue
        tid = entry["fields"].get("id", rel)
        if old is None:
            moved = [r for r, o in snap.items() if r not in current and o["fields"].get("id") == tid]
            if moved:
                found.append((p, tid, "moved or renamed outside aw: %s -> %s" % (moved[0], rel)))
            else:
                found.append((p, tid, "created outside aw: %s (status %s)"
                              % (entry["fields"].get("title"), entry["fields"].get("status"))))
            continue
        if old["sha"] == entry["sha"]:
            continue
        diffs = []
        keys = sorted(set(old["fields"]) | set(entry["fields"]))
        for k in keys:
            if k in ("updated_date",):
                continue
            a, b = old["fields"].get(k), entry["fields"].get(k)
            if a != b:
                diffs.append("%s: %s -> %s" % (k, _fmt(a), _fmt(b)))
        if old["body_sha"] != entry["body_sha"]:
            diffs.append("text edited")
        found.append((p, tid, "edited outside aw: " + ("; ".join(diffs) or "formatting only")))
    for rel, old in snap.items():
        if rel not in current:
            tid = old["fields"].get("id", rel)
            if not any(f[1] == tid for f in found):
                found.append((None, tid, "deleted outside aw: %s" % rel))
    return found


def _fmt(v):
    if isinstance(v, list):
        return ",".join(str(x) for x in v) or "none"
    return "none" if v in (None, "") else str(v)


def cmd_check(args):
    ws = Workspace.find()
    with ws.lock():
        sync = sync_problems(ws)
        for kind, text, fix in sync:
            print("SYNC %s\n      fix: %s" % (text, fix))
        if any(k != "duplicate" for k, _, _ in sync):
            print("PROBLEM fix the sync conflicts above first; aw cannot read the workspace reliably until then")
            return 1
        for n in repair_state(ws):
            print("NOTE %s" % n)
        host = other_host_note(ws)
        if host:
            print("NOTE %s" % host)
        problems = validate(ws)
        if sync:  # duplicates are listed above with their fix
            problems = [p for p in problems if " also used by " not in p]
        state, fmt = detect_format(ws.root)
        if state != "current":
            problems.insert(0, format_problem(state, fmt, ws.ws))
        if args.record:
            ws.require_writable()
        edits = direct_edits(ws)
        for _, item, change in edits:
            print("DIRECT EDIT %s: %s" % (item, change))
        if args.record and edits:
            who, harness = actor(args)
            for _, item, change in edits:
                ws.journal("external", "-", item, "%s (noticed by %s in %s)" % (change, who, harness))
            ws.update_snapshot()
            print("recorded %d direct edit(s) in the journal" % len(edits))
        for pr in problems:
            print("PROBLEM %s" % pr)
    if not problems and not edits and not sync:
        print("ok")
    return 1 if problems or sync else 0


def cmd_round(args):
    """Start a round: record direct edits, then show everything since this agent's last round."""
    ws = Workspace.find()
    who, harness = actor(args)
    with ws.lock():
        repaired = repair_state(ws)
        edits = direct_edits(ws)
        for _, item, change in edits:
            ws.journal("external", "-", item, "%s (noticed by %s in %s)" % (change, who, harness))
        if edits:
            ws.update_snapshot()
        marks_path = ws.meta / "rounds.json"
        marks = read_state(marks_path)
        mark = marks.get(who) or {}
        lines = ws.journal_lines()
        seen = int(mark.get("lines", 0)) if isinstance(mark, dict) else 0
        new = lines[seen:]
        since = mark.get("at") if isinstance(mark, dict) else None
        marks[who] = {"at": now_iso(), "lines": len(lines), "harness": harness}
        atomic_write(marks_path, json.dumps(marks, indent=1, sort_keys=True))
        problems = validate(ws)
    print("Changes since %s's last round (%s):" % (who, since or "never"))
    for l in new:
        print("  " + l)
    if not new:
        print("  none")
    for n in repaired:
        print("NOTE %s" % n)
    for pr in problems:
        print("PROBLEM %s" % pr)
    return 1 if problems else 0


HANDOFF_STEPS = """For each task above that you worked on in this session:
1. Finished: tick its criteria (--check-ac N), write --summary (what was done, commits, files), set -s Done.
2. Not finished: keep it In Progress and assigned to you, and add a hand-off note:
   aw set TASK --append-notes "Hand-off {date} ({who}, {harness}): done: ...; next: ...; blocked by: ...; files/commits: ..." --by {who} --harness {harness}
3. Waiting on the user: set -s "Help Needed" and put the question in the note.
Then run `aw check`, and tell the user in a few lines: what is done, what is in progress with its next step,
and what waits on them. Do not start new work."""


def cmd_handoff(args):
    """List the tasks this session touched and print the hand-off steps (read-only)."""
    ws = Workspace.find()
    marks_path = ws.meta / "rounds.json"
    marks = read_state(marks_path)
    who, mark = args.by, None
    if who and isinstance(marks.get(who), dict):
        mark = marks[who]
    elif args.harness:
        same = [(k, m) for k, m in marks.items() if isinstance(m, dict) and m.get("harness") == args.harness]
        if same:
            who, mark = max(same, key=lambda km: km[1].get("at", ""))
    lines = ws.journal_lines()
    start = int(mark.get("lines", 0)) if mark else max(0, len(lines) - 30)
    pre = ws.prefix().upper() + "-"
    touched = []
    for l in lines[start:]:
        parts = [p.strip() for p in l.split(" | ")]
        if len(parts) >= 4 and parts[3].startswith(pre) and parts[3] not in touched:
            touched.append(parts[3])
    tasks = ws.load_tasks()
    final = ws.statuses()[-1]
    if who:
        for tid, (p, fm, _) in tasks.items():
            if fm.get("status") == "In Progress" and "@" + who in (fm.get("assignee") or []) and tid not in touched:
                touched.append(tid)
    who = who or "<you>"
    harness = args.harness or "<harness>"
    since = mark.get("at") if mark else "the last %d journal lines" % (len(lines) - start)
    out = ["# Hand-off: %s (%s)" % (who, harness), "",
           "Tasks touched since %s, and tasks in progress assigned to %s:" % (since, who), ""]
    shown = 0
    for tid in sorted(touched, key=_id_key):
        if tid not in tasks or "archive" in tasks[tid][0].parts:
            continue
        p, fm, body = tasks[tid]
        acs = ac_items(body)
        todo = [i + 1 for i, (done, _) in enumerate(acs) if not done]
        extra = (" · open criteria: %s" % ", ".join(map(str, todo))) if todo and fm.get("status") != final else ""
        out.append("- %s %s · %s · %s%s" % (tid, fm.get("title"), fm.get("status"),
                                            ",".join(fm.get("assignee") or []) or "unassigned", extra))
        shown += 1
    if not shown:
        out.append("- none: nothing to hand off")
    out += ["", HANDOFF_STEPS.format(date=now_iso()[:10], who=who, harness=harness)]
    print("\n".join(out))
    return 0


def _read_text_file(path):
    try:
        return Path(os.path.expanduser(path)).read_text(encoding="utf-8").strip("\n")
    except OSError as e:
        raise AwError("cannot read %s: %s" % (path, e))


def _texts_from_files(args):
    """--file / --description-file: text read from a file, so long or Markdown text needs no shell quoting."""
    if args.cmd == "comment":
        if args.file and args.text is not None:
            raise AwError("give the comment as text or with --file, not both")
        if args.file:
            args.text = _read_text_file(args.file)
        if not (args.text or "").strip():
            raise AwError("no comment text: give it as an argument or with --file")
    if args.cmd in ("new", "set") and getattr(args, "description_file", None):
        if args.description is not None:
            raise AwError("give the description with -d or --description-file, not both")
        args.description = _read_text_file(args.description_file)


def _doc_text(args):
    """--file wins over --text; None when neither was given."""
    if getattr(args, "file", None):
        try:
            return Path(os.path.expanduser(args.file)).read_text(encoding="utf-8")
        except OSError as e:
            raise AwError("cannot read %s: %s" % (args.file, e))
    return args.text


def _find_doc(ws, folder, did):
    d = ws.bl / folder
    hits = [p for p in d.glob("*.md") if (_front_id(p) or "").lower() == did.lower()] if d.exists() else []
    if not hits:
        raise AwError("no %s with id %s in %s" % (folder[:-1], did, d))
    return hits[0]


def _set_section(body, name, text):
    begin, end = "<!-- SECTION:%s:BEGIN -->" % name, "<!-- SECTION:%s:END -->" % name
    if begin in body and end in body:
        a, b = body.index(begin) + len(begin), body.index(end)
        return body[:a] + "\n" + text.strip() + "\n" + body[b:]
    return body.rstrip("\n") + "\n\n## %s\n\n%s\n%s\n%s\n" % (name.title(), begin, text.strip(), end)


def cmd_doc(args, kind):
    """Create a doc or decision, or update one when the first argument is its id (doc-3, decision-2)."""
    ws = Workspace.find()
    who, harness = actor(args)
    folder = "docs" if kind == "doc" else "decisions"
    text = _doc_text(args)
    with ws.lock():
        d = ws.bl / folder
        d.mkdir(parents=True, exist_ok=True)
        when = now_iso()
        if re.match(r"^%s-\d+$" % kind, args.title, re.I):  # update
            path = _find_doc(ws, folder, args.title)
            fm, body = split_doc(path.read_text(encoding="utf-8"))
            changed = []
            if kind == "doc":
                if text is None:
                    raise AwError("say what changes: --file FILE or --text TEXT")
                body = "\n" + text.strip() + "\n"
                changed.append("text")
            else:
                if getattr(args, "file", None):
                    body = "\n" + text.strip() + "\n"
                    changed.append("text")
                else:
                    for name, value in (("CONTEXT", args.context), ("DECISION", args.text),
                                        ("CONSEQUENCES", args.consequences)):
                        if value is not None:
                            body = _set_section(body, name, value)
                            changed.append(name.lower())
                if args.status and args.status != fm.get("status"):
                    changed.append("status: %s -> %s" % (fm.get("status"), args.status))
                    fm["status"] = args.status
                if not changed:
                    raise AwError("say what changes: --file, --text, --context, --consequences or --status")
            if getattr(args, "title_new", None):
                fm["title"] = args.title_new
            fm["updated_date"] = when
            target = path.with_name("%s - %s.md" % (fm["id"], slugify(str(fm["title"]))))
            atomic_write(target, join_doc(fm, body))
            if target != path:
                os.unlink(str(path))
            did = fm["id"]
            change = "updated %s %s (%s)%s" % (kind, fm["title"], ", ".join(changed),
                                              (". " + args.message) if args.message else "")
        else:  # create
            nums = [int(m.group(1)) for p in d.glob("*.md")
                    for m in [re.match(r"^%s-(\d+)" % kind, p.name)] if m]
            did = "%s-%d" % (kind, max(nums, default=0) + 1)
            if kind == "doc":
                fm = {"id": did, "title": args.title, "type": "other", "created_date": when}
                body = "\n" + (text.strip() + "\n" if text else "")
            elif getattr(args, "file", None):
                fm = {"id": did, "title": args.title, "date": when, "status": args.status or "proposed"}
                body = "\n" + text.strip() + "\n"
            else:
                fm = {"id": did, "title": args.title, "date": when, "status": args.status or "proposed"}
                body = ("## Context\n\n<!-- SECTION:CONTEXT:BEGIN -->\n%s\n<!-- SECTION:CONTEXT:END -->\n\n"
                        "## Decision\n\n<!-- SECTION:DECISION:BEGIN -->\n%s\n<!-- SECTION:DECISION:END -->\n\n"
                        "## Consequences\n\n<!-- SECTION:CONSEQUENCES:BEGIN -->\n%s\n<!-- SECTION:CONSEQUENCES:END -->\n"
                        % (args.context or "", text or "", args.consequences or ""))
            path = d / ("%s - %s.md" % (did, slugify(args.title)))
            atomic_write(path, join_doc(fm, body))
            change = "created %s: %s" % (kind, args.title)
        line = ws.journal(who, harness, did, change, when)
    print(did)
    print(line, file=sys.stderr)
    return 0


# --------------------------------------------------------------------------- migration from format 1

AGENT_ALIASES = {"grace-hopper": "grace", "robert-boyle": "robert", "leonardo-da-vinci": "leonardo",
                 "hypatia-scroll": "hypatia"}
KNOWN_AGENTS = {"grace", "jarvis", "hypatia", "robert", "oracle", "maestro", "thoth", "leonardo",
                "generalist", "data"}
STATUS_RULES = [  # (regex on the recorded status, new status). First match wins.
    (r"\b(complete|completed|done|approved|finished|merged)\b", "Done"),
    (r"\b(in[ _-]?progress|running|started|degraded)\b", "In Progress"),
    (r"\bblocked\b", "Blocked"),
    (r"\b(awaiting|waiting for (the )?(owner|user)|owner review|needs? (owner|user))\b", "Help Needed"),
    (r"\b(todo|to do|pending|ready|not started|planned|unchecked|remaining)\b", "To Do"),
]


def map_status(raw):
    text = (raw or "").lower().replace("*", "")
    for rx, st in STATUS_RULES:
        if re.search(rx, text):
            return st, rx
    return "Unknown", None


def norm_agent(name):
    n = re.sub(r"\s+", "-", str(name).strip().lower().lstrip("@"))
    n = re.sub(r"[^a-z\-]", "", n)
    n = AGENT_ALIASES.get(n, n)
    return n if n in KNOWN_AGENTS else None


class _Coverage:
    """Which source lines went somewhere other than legacy-v1."""

    def __init__(self):
        self.files = {}

    def add_file(self, rel, text):
        self.files[rel] = {"lines": text.splitlines(), "used": set()}

    def use(self, rel, start, end=None):
        f = self.files[rel]
        end = start if end is None else end
        f["used"].update(range(start, end + 1))

    def use_all(self, rel):
        self.use(rel, 1, len(self.files[rel]["lines"]))

    def unused(self, rel):
        f = self.files[rel]
        return [(i + 1, l) for i, l in enumerate(f["lines"])
                if (i + 1) not in f["used"] and l.strip() and not re.fullmatch(r"[-|: ]+", l.strip())]


def _md_sections(lines, level):
    """Yield (heading, start_line, end_line) with 1-based inclusive lines, outside code fences."""
    marks, fence = [], False
    for i, l in enumerate(lines):
        if l.startswith("```"):
            fence = not fence
        if not fence and re.match(r"^%s (?!#)" % ("#" * level), l):
            marks.append(i)
    for k, i in enumerate(marks):
        end = (marks[k + 1] if k + 1 < len(marks) else len(lines)) - 1
        while end > i and not lines[end].strip():
            end -= 1
        yield lines[i][level + 1:].strip(), i + 1, end + 1


def _md_tables(lines):
    """Yield (header_cells, [(line_no, cells)]) for each pipe table."""
    i = 0
    while i < len(lines):
        if lines[i].lstrip().startswith("|") and i + 1 < len(lines) and re.match(r"^\s*\|[\s:\-|]+\|\s*$", lines[i + 1]):
            head = [c.strip() for c in lines[i].strip().strip("|").split("|")]
            rows, j = [], i + 2
            while j < len(lines) and lines[j].lstrip().startswith("|"):
                rows.append((j + 1, [c.strip() for c in lines[j].strip().strip("|").split("|")]))
                j += 1
            yield head, rows, i + 1
            i = j
        else:
            i += 1


def _clean(s):
    return re.sub(r"\*\*|`", "", s).strip()


class MigrationPlan:
    def __init__(self, project):
        self.project = Path(project).resolve()
        self.old = self.project / WS_DIR
        self.cov = _Coverage()
        self.tasks = []        # dicts
        self.docs = []         # (title, text, source)
        self.decisions = []    # (title, text, source)
        self.journal = []      # (when, who, item_key_or_text, text, source)
        self.copies = []       # (src_rel, dest_rel)  dest relative to new workspace
        self.flags = []        # (kind, text) things for the user
        self.sources = []      # (rel, size)

    # ---- helpers
    def rel(self, p):
        return str(Path(p).relative_to(self.project))

    def read(self, p):
        text = Path(p).read_text(encoding="utf-8", errors="replace")
        rel = self.rel(p)
        self.cov.add_file(rel, text)
        self.sources.append((rel, len(text)))
        return rel, text

    def task(self, key, title, source, **kw):
        t = {"key": key, "title": title, "source": source, "status_raw": None, "status": "Unknown",
             "rule": None, "assignee": [], "deps": [], "parent": None, "description": "", "notes": [],
             "ac": [], "summary": "", "labels": ["migrated"], "refs": [], "aliases": set()}
        t.update(kw)
        self.tasks.append(t)
        return t

    def find(self, key):
        for t in self.tasks:
            if t["key"] == key or key in t["aliases"]:
                return t
        return None

    def set_status(self, t, raw):
        t["status_raw"] = raw
        t["status"], t["rule"] = map_status(raw)
        if t["status"] == "Unknown":
            self.flags.append(("unknown", "%s (%s): no recognised status%s; set it after migration"
                               % (t["key"], t["title"], (" (recorded: %r)" % raw) if raw else "")))

    # ---- detection
    def detect(self):
        if not self.old.is_dir():
            raise AwError("no %s in %s" % (WS_DIR, self.project))
        if (self.old / BACKLOG_DIR / "config.yml").exists():
            raise AwError("%s is already format %d" % (self.old, AW_FORMAT))

    # ---- parsers
    def parse_task_plan(self, p):
        rel, text = self.read(p)
        lines = text.splitlines()
        for head, rows, at in _md_tables(lines):
            low = [h.lower() for h in head]
            if "id" not in low or "status" not in low:
                continue
            self.cov.use(rel, at, at + 1)
            col = {h: low.index(h) for h in low}
            for ln, cells in rows:
                cells += [""] * (len(head) - len(cells))
                lid = _clean(cells[col["id"]])
                title = _clean(cells[col.get("task", 1)])
                t = self.task("legacy:" + lid, title, "%s:%d" % (rel, ln), labels=["migrated", "legacy-" + lid])
                m = re.search(r"plan Task (\d+)", title)
                if m:
                    t["aliases"].add("plan-task-" + m.group(1))
                if "assigned" in col:
                    who = norm_agent(_clean(cells[col["assigned"]]))
                    if who:
                        t["assignee"] = [who]
                    elif _clean(cells[col["assigned"]]):
                        t["notes"].append("Assigned (recorded): %s" % _clean(cells[col["assigned"]]))
                if "dependson" in col:
                    raw = _clean(cells[col["dependson"]])
                    for d in re.split(r"[,\s]+", raw):
                        if re.fullmatch(r"t\d+[a-z]?", d):
                            t["deps"].append("legacy:" + d)
                    if raw and raw not in ("—", "-") and not re.fullmatch(r"(t\d+[a-z]?[,\s]*)+", raw):
                        t["notes"].append("Depends on (recorded): %s" % raw)
                status_cell = _clean(cells[col["status"]])
                head_word = re.split(r"\s+[—-]\s+", status_cell, maxsplit=1)
                self.set_status(t, head_word[0])
                if len(head_word) > 1:
                    t["notes"].append("Status detail (recorded): %s" % head_word[1])
                self.cov.use(rel, ln)
        for heading, s, e in _md_sections(lines, 2):
            m = re.match(r"^(t\d+[a-z]?)\b", heading)
            if not m:
                continue
            t = self.find("legacy:" + m.group(1))
            if not t:
                continue
            body = "\n".join(lines[s:e])
            if "acceptance" in heading.lower():
                for i in range(s, e):
                    mm = re.match(r"^\d+\.\s+(.*)$", lines[i])
                    if mm:
                        item = mm.group(1)
                        t["ac"].append([bool(re.search(r"\bPASS\b", item)), item])
                        self.cov.use(rel, i + 1)
                rest = [l for i, l in enumerate(lines[s:e], start=s + 1)
                        if not re.match(r"^\d+\.\s", l) and l.strip()]
                if rest:
                    t["notes"].append("### %s (notes)\n%s" % (heading, "\n".join(rest)))
            else:
                t["notes"].append("### %s\n%s" % (heading, body.strip()))
            self.cov.use(rel, s, e)
        self.copies.append((rel, "legacy-v1/" + rel))

    def parse_project_plan(self, p, task_plan_newer):
        rel, text = self.read(p)
        lines = text.splitlines()
        used_tables = []
        for head, rows, at in _md_tables(lines):
            low = [h.lower() for h in head]
            if "task" not in low or "status" not in low:
                continue
            used_tables.append((at, rows[-1][0] if rows else at + 1))
            self.cov.use(rel, at, at + 1)
            col = {h: low.index(h) for h in low}
            for ln, cells in rows:
                cells += [""] * (len(head) - len(cells))
                num = _clean(cells[col.get("#", 0)])
                title = _clean(cells[col["task"]])
                notes = _clean(cells[col["notes"]]) if "notes" in col else ""
                status = _clean(cells[col["status"]])
                owner = _clean(cells[col["owner"]]) if "owner" in col else ""
                m = re.search(r"plan Task (\d+)", notes + " " + title)
                alias = "plan-task-" + m.group(1) if m else None
                existing = self.find(alias) if alias else None
                src = "%s:%d" % (rel, ln)
                if existing:
                    other_status, _ = map_status(status)
                    if other_status != existing["status"]:
                        self.flags.append(("conflict", "%s (%s): project-plan.md says %r, task-plan.md says %r; "
                                           "marked Unknown, both kept in its notes"
                                           % (existing["key"], existing["title"][:50], status,
                                              existing["status_raw"])))
                        existing["notes"].insert(0, "Conflicting statuses: task-plan.md %r, project-plan.md %r"
                                                 % (existing["status_raw"], status))
                        existing["status_raw"] = "conflict: %s / %s" % (existing["status_raw"], status)
                        existing["status"], existing["rule"] = "Unknown", None
                    existing["notes"].append("Also listed in project-plan.md (%s): %s | owner %s | status %s | %s"
                                             % (src, title, owner, status, notes))
                else:
                    key = "plan:%s" % (num if num and num not in ("—", "-") else slugify(title).lower())
                    t = self.task(key, title, src)
                    self.set_status(t, status)
                    who = norm_agent(owner)
                    if who:
                        t["assignee"] = [who]
                    elif owner and owner not in ("—", "-", "unassigned"):
                        t["notes"].append("Owner (recorded): %s" % owner)
                    if notes:
                        t["notes"].append("Notes (recorded): %s" % notes)
                self.cov.use(rel, ln)
        rest = [l for i, l in enumerate(lines, start=1)
                if not any(a <= i <= b for a, b in used_tables)]
        if any(l.strip() for l in rest):
            self.decisions.append(("Standing decisions and gates (from project-plan.md)",
                                   "\n".join(rest).strip(), rel))
            for i in range(1, len(lines) + 1):
                if not any(a <= i <= b for a, b in used_tables):
                    self.cov.use(rel, i)
        self.copies.append((rel, "legacy-v1/" + rel))

    def parse_summary(self, p):
        rel, text = self.read(p)
        lines = text.splitlines()
        sections = list(_md_sections(lines, 2))
        for heading, s, e in reversed(sections):  # oldest first
            m = re.match(r"^(\d{4}-\d\d-\d\d)\s*[—-]\s*(.*)$", heading)
            if not m:
                continue
            date, title = m.group(1), m.group(2)
            who = "unknown"
            mw = re.search(r"\(([^)]*)\)\s*$", title)
            if mw:
                who = norm_agent(re.split(r"\s*(→|->)\s*", mw.group(1))[0]) or "unknown"
            when = date + "T00:00:00Z"
            self.journal.append((when, who, None, "session: %s (time not recorded)" % title, "%s:%d" % (rel, s)))
            self.cov.use(rel, s)
            group = ""
            i = s
            while i < e:
                l = lines[i]
                if re.match(r"^\*\*[^*]+:\*\*", l.strip()) and not l.strip().startswith("- "):
                    gm = re.match(r"^\*\*([^*]+):\*\*\s*(.*)$", l.strip())
                    group = gm.group(1)
                    if gm.group(2):
                        self.journal.append((when, who, None, "%s: %s" % (group, gm.group(2)), "%s:%d" % (rel, i + 1)))
                    self.cov.use(rel, i + 1)
                    i += 1
                    continue
                if l.startswith("- "):
                    j = i + 1
                    while j < e and lines[j].startswith("  ") and not lines[j].startswith("- "):
                        j += 1
                    item = " ".join(x.strip() for x in lines[i:j])[2:]
                    tids = sorted(set(re.findall(r"\b(t\d+[a-z]?)\b", item)))
                    key = "legacy:" + tids[0] if len(tids) == 1 else None
                    self.journal.append((when, who, key, ("%s: " % group if group else "") + item,
                                         "%s:%d-%d" % (rel, i + 1, j)))
                    self.cov.use(rel, i + 1, j)
                    i = j
                    continue
                if l.strip():
                    self.journal.append((when, who, None, ("%s: " % group if group else "") + l.strip(),
                                         "%s:%d" % (rel, i + 1)))
                    self.cov.use(rel, i + 1)
                i += 1
        self.copies.append((rel, "legacy-v1/" + rel))

    def parse_agent_dir(self, d):
        agent = norm_agent(d.name) or d.name
        if d.name != agent:
            self.flags.append(("renamed", "agents/%s renamed to agents/%s" % (d.name, agent)))
        for f in sorted(d.rglob("*")):
            if not f.is_file():
                continue
            rel, text = self.read(f)
            self.copies.append((rel, "legacy-v1/" + rel))
            if f.name == "context.md":
                self.copies.append((rel, "agents/%s/notes.md" % agent))
                self.cov.use_all(rel)
            elif f.name == "tasks.md":
                self.parse_agent_tasks(rel, text, agent)
            elif f.suffix == ".md":
                title = (re.search(r"^# (.+)$", text, re.M) or [None, f.stem])[1]
                self.docs.append((title, text, rel))
                self.cov.use_all(rel)
            else:
                self.copies.append((rel, "agents/%s/%s" % (agent, f.relative_to(d))))
                self.cov.use_all(rel)

    def parse_agent_tasks(self, rel, text, agent):
        lines = text.splitlines()
        title_line = (re.search(r"^# (.+)$", text, re.M) or [None, "Tasks"])[1]
        self.cov.use(rel, 1)
        for heading, s, e in _md_sections(lines, 2):
            checks = [i for i in range(s, e) if re.match(r"^- \[( |x|X)\] ", lines[i])]
            low = heading.lower()
            if checks:
                parent = self.task("%s:%s" % (rel, slugify(heading).lower()),
                                   "%s: %s" % (title_line, re.sub(r"\s*\(.*\)$", "", heading)),
                                   "%s:%d" % (rel, s), assignee=[agent])
                if not parent["title"].endswith(heading):
                    parent["notes"].append("Original heading: %s" % heading)
                self.cov.use(rel, s)
                done_all = True
                for n, i in enumerate(checks):
                    j = i + 1
                    while j < e and lines[j].startswith("  "):
                        j += 1
                    raw = " ".join(x.strip() for x in lines[i:j])
                    m = re.match(r"^- \[( |x|X)\] (.*)$", raw)
                    checked, item = m.group(1).lower() == "x", m.group(2)
                    parts = re.split(r"\s*←\s*", item, maxsplit=1)
                    t = self.task("%s:%d" % (rel, i + 1), parts[0][:120], "%s:%d" % (rel, i + 1),
                                  assignee=[agent], parent=parent["key"])
                    if len(parts[0]) > 120:
                        t["description"] = parts[0]
                    if checked:
                        self.set_status(t, "done")
                        if len(parts) > 1:
                            t["summary"] = parts[1]
                    else:
                        if len(parts) > 1 and re.search(r"\bDONE\b", parts[1]):
                            t["notes"].append("Recorded note: %s" % parts[1])
                            self.set_status(t, "")
                            self.flags.append(("conflict", "%s (%s): checkbox unticked but its note says DONE; "
                                               "marked Unknown" % (t["key"], t["title"][:60])))
                        else:
                            self.set_status(t, "unchecked")
                            if len(parts) > 1:
                                t["notes"].append("Recorded note: %s" % parts[1])
                    done_all = done_all and t["status"] == "Done"
                    self.cov.use(rel, i + 1, j)
                self.set_status(parent, "done" if done_all else "")
                if not done_all:
                    parent["status"], parent["status_raw"] = ("Unknown", "mixed subtasks")
                    self.flags = [f for f in self.flags if parent["key"] not in f[1]]
                    self.flags.append(("unknown", "%s (%s): subtasks not all done; set its status"
                                       % (parent["key"], parent["title"])))
                other = [l for l in lines[s:e] if l.strip() and not re.match(r"^- \[( |x|X)\] |^  ", l)]
                if other:
                    parent["notes"].append("\n".join(other))
                    self.cov.use(rel, s, e)
            elif "finding" in low or any(re.match(r"^### .*\(remaining\)", lines[i]) for i in range(s, e)):
                parent = self.task("%s:%s" % (rel, slugify(heading).lower()),
                                   re.sub(r"\s*\(.*\)$", "", heading), "%s:%d" % (rel, s), assignee=[agent])
                if parent["title"] != heading:
                    parent["notes"].append("Original heading: %s" % heading)
                self.cov.use(rel, s)
                sub, open_items = None, 0
                for i in range(s, e):
                    l = lines[i]
                    if l.startswith("### "):
                        sub = l[4:].strip()
                        self.cov.use(rel, i + 1)
                    elif l.startswith("- ") and sub and "remaining" in sub.lower():
                        t = self.task("%s:%d" % (rel, i + 1), _clean(l[2:])[:120], "%s:%d" % (rel, i + 1),
                                      assignee=[agent], parent=parent["key"],
                                      labels=["migrated", "review-finding"])
                        t["description"] = "%s\n\n%s" % (sub, l[2:])
                        self.set_status(t, "remaining")
                        open_items += 1
                        self.cov.use(rel, i + 1)
                    elif l.strip():
                        parent["notes"].append(("%s: " % sub if sub else "") + l)
                        self.cov.use(rel, i + 1)
                self.set_status(parent, "remaining" if open_items else "done")
            else:
                target = next((t for t in self.tasks if t["key"].startswith(rel + ":") and t["parent"] is None), None)
                block = "\n".join(lines[s - 1:e])
                if target:
                    target["notes"].append(block)
                else:
                    self.docs.append(("%s: %s" % (title_line, heading), block, rel))
                self.cov.use(rel, s, e)
        self.copies.append((rel, "legacy-v1/" + rel))

    def parse_folder(self, d):
        files = sorted(f for f in d.rglob("*") if f.is_file())
        texts = {}
        for f in files:
            rel, text = self.read(f)
            texts[f] = (rel, text)
            self.copies.append((rel, "legacy-v1/" + rel))
        is_review = any(re.search(r"Reviewer:\s*Robert", t) for _, t in texts.values())
        if is_review:
            dates = sorted(set(m for _, t in texts.values() for m in re.findall(r"Date:\s*(\d{4}-\d\d-\d\d)", t)))
            dest = "agents/robert/reviews/%s%s" % (d.name, ("-" + dates[0]) if dates else "")
            for f, (rel, _) in texts.items():
                self.copies.append((rel, "%s/%s" % (dest, f.relative_to(d))))
                self.cov.use_all(rel)
            self.flags.append(("link", "%s moved to %s; no task in the old files covers this review, so it is "
                               "not linked to one" % (self.rel(d), dest)))
            return
        for f, (rel, text) in texts.items():
            if f.suffix != ".md":
                self.copies.append((rel, "docs-files/%s/%s" % (d.name, f.relative_to(d))))
                self.cov.use_all(rel)
                continue
            title = (re.search(r"^# (.+)$", text, re.M) or [None, f.stem])[1]
            self.docs.append(("%s/%s: %s" % (d.name, f.name, title), text, rel))
            self.cov.use_all(rel)
            self.parse_plan_tasks(rel, text, d.name)

    def parse_plan_tasks(self, rel, text, area):
        lines = text.splitlines()
        found = []
        for heading, s, e in _md_sections(lines, 3):
            m = re.match(r"^Task ([A-Z]\d+[a-z]?):\s*(.*?)\s*\((.*)\)\s*$", heading)
            if not m:
                continue
            tid, title, meta = m.groups()
            t = self.task("%s:%s" % (area, tid), "%s %s" % (tid, title), "%s:%d" % (rel, s),
                          labels=["migrated", area])
            t["description"] = "\n".join(lines[s:e]).strip()
            t["refs"] = [rel]
            owners = [norm_agent(w) for w in re.findall(r"[a-z]+", meta.split("depends")[0])]
            t["assignee"] = [o for o in owners if o]
            dep = re.search(r"depends on ([^;)]*)", meta)
            if dep:
                for d in re.findall(r"\b([A-Z]\d+[a-z]?)\b", dep.group(1)):
                    t["deps"].append("%s:%s" % (area, d))
            self.set_status(t, "")
            found.append(t)
        if found:
            self.flags.append(("unknown-plan", "%d tasks from %s have no recorded status (%s): you set them, or ask "
                               "for a check against the git history" % (len(found), rel,
                                                                        ", ".join(t["title"].split()[0] for t in found))))
            self.flags = [f for f in self.flags if not (f[0] == "unknown" and any(t["key"] in f[1] for t in found))]

    def parse_superpowers(self):
        sdd = self.project / ".superpowers" / "sdd"
        if not sdd.is_dir():
            return
        for f in sorted(sdd.rglob("*")):
            if not f.is_file():
                continue
            rel, text = self.read(f)
            self.copies.append((rel, "legacy-v1/" + rel))
            inner = f.relative_to(sdd)
            if f.name != ".gitignore":
                self.copies.append((rel, "agents/grace/sdd/%s" % inner))
            self.cov.use_all(rel)
        for run in sorted(p for p in sdd.iterdir() if p.is_dir()):
            cand = [t for t in self.tasks if re.search(r"\bSDD\b", " ".join([t["title"]] + t["notes"]))]
            dest = "agents/grace/sdd/%s" % run.name
            if len(cand) == 1:
                cand[0]["refs"].append(dest)
                self.flags.append(("link", "Superpowers run %s linked to %s (%s): the only task that mentions an "
                                   "SDD run; check" % (run.name, cand[0]["key"], cand[0]["title"][:60])))
            else:
                self.flags.append(("link", "Superpowers run %s copied to %s; no single task to link it to"
                                   % (run.name, dest)))
        self.flags.append(("outside", ".superpowers/sdd/ is copied in; the originals in the project are left in place"))

    def build(self):
        self.detect()
        tp, pp = self.old / "task-plan.md", self.old / "project-plan.md"
        if tp.exists():
            self.parse_task_plan(tp)
        if pp.exists():
            self.parse_project_plan(pp, (not tp.exists()) or tp.stat().st_mtime >= pp.stat().st_mtime)
        for name in ("project-memory.md",):
            p = self.old / name
            if p.exists():
                rel, text = self.read(p)
                self.docs.append(("Project memory", text, rel))
                self.cov.use_all(rel)
                self.copies.append((rel, "legacy-v1/" + rel))
        sm = self.old / "project-summary.md"
        if sm.exists():
            self.parse_summary(sm)
        ag = self.old / "agents"
        if ag.is_dir():
            for d in sorted(x for x in ag.iterdir() if x.is_dir()):
                self.parse_agent_dir(d)
        handled = {"task-plan.md", "project-plan.md", "project-memory.md", "project-summary.md", "agents"}
        for x in sorted(self.old.iterdir()):
            if x.name in handled or x.name.startswith("."):
                continue
            if x.is_dir():
                self.parse_folder(x)
            elif x.is_file():
                rel, text = self.read(x)
                self.copies.append((rel, "legacy-v1/" + rel))
                if x.suffix == ".md":
                    self.docs.append((x.stem, text, rel))
                    self.cov.use_all(rel)
        self.parse_superpowers()
        for t in self.tasks:
            if t["status"] == "Done" and any(not done for done, _ in t["ac"]):
                self.flags.append(("conflict", "%s (%s): recorded as done, but %d of %d acceptance items are not "
                                   "ticked; status kept, items left as recorded"
                                   % (t["key"], t["title"][:50], sum(1 for d, _ in t["ac"] if not d), len(t["ac"]))))
            missing = [d for d in t["deps"] if not self.find(d)]
            for d in missing:
                t["deps"].remove(d)
                t["notes"].append("Dependency %s was recorded but no such task exists" % d)
        return self


def write_migration(plan, dest_root, apply=False):
    """Create the format 2 workspace under dest_root/.agents-workspace and return report text."""
    dest_root = Path(dest_root).resolve()
    if (dest_root / WS_DIR / BACKLOG_DIR).exists():
        raise AwError("%s already has a format 2 workspace" % dest_root)
    args = argparse.Namespace(root=str(dest_root), name=plan.project.name, statuses=None,
                              by="migration", harness="aw", migrating=apply)
    if not apply:
        (dest_root / WS_DIR).mkdir(parents=True, exist_ok=True)
    cmd_init_quiet(args)
    ws = Workspace(dest_root)
    when0 = now_iso()
    # 1. verbatim copies (legacy-v1 first)
    for src_rel, dst in plan.copies:
        src = plan.project / src_rel
        target = ws.ws / dst
        target.parent.mkdir(parents=True, exist_ok=True)
        data = src.read_bytes()
        if dst.startswith("agents/") and dst.endswith("notes.md"):
            data = ("<!-- migrated from %s on %s -->\n\n" % (src_rel, when0[:10])).encode() + data
        target.write_bytes(data)
    # 2. journal: old summary lines first, with their dates
    key_to_id = {}
    pre = ws.prefix().upper()
    n = 0
    order = [t for t in plan.tasks if t["parent"] is None] + [t for t in plan.tasks if t["parent"] is not None]
    children = {}
    for t in order:
        if t["parent"] is None:
            n += 1
            key_to_id[t["key"]] = "%s-%d" % (pre, n)
        else:
            pid = key_to_id[t["parent"]]
            children[pid] = children.get(pid, 0) + 1
            key_to_id[t["key"]] = "%s.%d" % (pid, children[pid])
    for t in plan.tasks:
        for a in t["aliases"]:
            key_to_id[a] = key_to_id[t["key"]]
    for when, who, key, text, src in plan.journal:
        item = key_to_id.get(key, "legacy") if key else "legacy"
        ws.journal(who, "legacy", item, "%s [from %s]" % (text, src), when)
    ws.journal("migration", "aw", "workspace", "migration from format 1 started; source %s" % plan.project)
    # 3. tasks
    ordinal = 0
    for t in order:
        tid = key_to_id[t["key"]]
        ordinal += 1000
        fm = {"id": tid, "title": t["title"], "status": t["status"],
              "assignee": ["@" + a for a in t["assignee"]], "created_date": when0,
              "labels": t["labels"], "dependencies": [key_to_id[d] for d in t["deps"] if d in key_to_id]}
        if t["refs"]:
            fm["references"] = t["refs"]
        if t["parent"]:
            fm["parent_task_id"] = key_to_id[t["parent"]]
        fm["ordinal"] = ordinal
        body = "\n"
        if t["description"]:
            body = set_section(body, "DESCRIPTION", t["description"])
        if t["ac"]:
            body = set_ac_items(body, t["ac"])
        if t["notes"]:
            body = set_section(body, "NOTES", "\n\n".join(t["notes"]))
        if t["summary"]:
            body = set_section(body, "FINAL_SUMMARY", t["summary"])
        change = "migrated from %s (recorded status %r -> %s)" % (t["source"], t["status_raw"], t["status"])
        routed = route_to_user(fm)
        if routed:
            change += "; " + routed
        t["final_assignee"] = [a.lstrip("@") for a in fm["assignee"]]
        record(ws, ws.task_path(tid, t["title"]), fm, body, "migration", "aw", change)
    # 4. docs and decisions
    dn = 0
    for title, text, src in plan.docs:
        dn += 1
        did = "doc-%d" % dn
        fm = {"id": did, "title": title, "type": "other", "created_date": when0}
        atomic_write(ws.bl / "docs" / ("%s - %s.md" % (did, slugify(title))),
                     join_doc(fm, "\n<!-- migrated from %s -->\n\n%s" % (src, text)))
        ws.journal("migration", "aw", did, "doc migrated from %s" % src)
    for k, (title, text, src) in enumerate(plan.decisions, 1):
        did = "decision-%d" % k
        fm = {"id": did, "title": title, "date": when0, "status": "accepted"}
        body = ("## Context\n\n<!-- SECTION:CONTEXT:BEGIN -->\nMigrated from %s.\n<!-- SECTION:CONTEXT:END -->\n\n"
                "## Decision\n\n<!-- SECTION:DECISION:BEGIN -->\n%s\n<!-- SECTION:DECISION:END -->\n\n"
                "## Consequences\n\n<!-- SECTION:CONSEQUENCES:BEGIN -->\n<!-- SECTION:CONSEQUENCES:END -->\n"
                % (src, text))
        atomic_write(ws.bl / "decisions" / ("%s - %s.md" % (did, slugify(title))), join_doc(fm, body))
        ws.journal("migration", "aw", did, "decision migrated from %s" % src)
    ws.update_snapshot()
    ws.journal("migration", "aw", "workspace", "migration finished: %d tasks, %d docs, %d decisions, %d files copied"
               % (len(plan.tasks), len(plan.docs), len(plan.decisions), len(plan.copies)))
    report = migration_report(plan, ws, key_to_id, apply)
    atomic_write(ws.ws / "MIGRATION.md", report)
    return report, ws


def cmd_init_quiet(args):
    import io
    import contextlib
    with contextlib.redirect_stdout(io.StringIO()):
        cmd_init(args)


def migration_report(plan, ws, key_to_id, applied):
    out = ["# Migration report: %s" % plan.project.name, "",
           "Mode: %s. Source: `%s`. Built: %s." % ("applied" if applied else "dry run (preview only; the project "
                                                     "was not changed)", plan.project, now_iso()), ""]
    out += ["```mermaid", "flowchart LR"]
    out += ['  A["task-plan.md, project-plan.md, agents/*/tasks.md, plan docs"] --> T["%d tasks"]' % len(plan.tasks),
            '  B["project-summary.md"] --> J["%d journal lines"]' % len(plan.journal),
            '  C["memory, designs, plans, references"] --> D["%d docs"]' % len(plan.docs),
            '  E["standing decisions and gates"] --> X["%d decisions"]' % len(plan.decisions),
            '  F["context.md, reviews, .superpowers ledgers"] --> G["agents/ folders"]',
            '  ALL["every original file"] --> L["legacy-v1/ (unchanged copy)"]', "```", ""]
    by_status = {}
    for t in plan.tasks:
        by_status[t["status"]] = by_status.get(t["status"], 0) + 1
    out += ["## Tasks by status", "", "| Status | Tasks |", "|---|---|"]
    out += ["| %s | %d |" % (s, by_status.get(s, 0)) for s in ws.statuses() if by_status.get(s)]
    out += ["", "## Needs you", ""]
    inbox = [t for t in plan.tasks if "user" in t.get("final_assignee", [])]
    if inbox:
        out += ["%d tasks are assigned to you (`@user` first, label `%s`): `aw list --owner user`. "
                "Setting a new status takes you off again." % (len(inbox), USER_LABEL), ""]
    kinds = [("unknown-plan", "Tasks without a recorded status"), ("unknown", "Other tasks set to Unknown"),
             ("conflict", "Conflicts between old files"), ("link", "Links to check"),
             ("renamed", "Renamed agent folders"), ("outside", "Files outside the workspace")]
    keys = sorted(key_to_id, key=len, reverse=True)

    def ids(text):
        for k in keys:
            text = text.replace(k, key_to_id[k])
        return text

    for kind, label in kinds:
        items = [ids(f[1]) for f in plan.flags if f[0] == kind]
        if items:
            out += ["**%s**" % label, ""] + ["- %s" % i for i in items] + [""]
    out += ["## Status mapping used", "", "| Recorded status | New status | Tasks |", "|---|---|---|"]
    seen = {}
    for t in plan.tasks:
        k = (str(t["status_raw"]), t["status"])
        seen[k] = seen.get(k, 0) + 1
    for (raw, st), c in sorted(seen.items()):
        out.append("| %s | %s | %d |" % (raw.replace("|", "/") if raw not in ("None", "") else "(none)", st, c))
    out += ["", "## Tasks", "", "| New ID | Title | Status | Owner | From |", "|---|---|---|---|---|"]
    for t in sorted(plan.tasks, key=lambda t: _id_key(key_to_id[t["key"]])):
        out.append("| %s | %s | %s | %s | `%s` |" % (key_to_id[t["key"]], t["title"].replace("|", "/")[:80],
                                                      t["status"], ",".join(t.get("final_assignee", t["assignee"])) or "-",
                                                      t["source"]))
    originals = sorted({src for src, dst in plan.copies
                        if dst.startswith("legacy-v1/") and src.startswith(WS_DIR + "/")})
    outside = sorted({src for src, dst in plan.copies
                      if dst.startswith("legacy-v1/") and not src.startswith(WS_DIR + "/")})
    out += ["", "## On apply: originals moved into legacy-v1/", "",
            "%s The %d original files inside `%s/` are moved to `legacy-v1/` under the same path, so the "
            "workspace holds only the new layout. Each one is compared byte for byte with its copy first. "
            "Files outside the workspace stay where they are (%d, listed below)."
            % ("Planned, not done in this dry run." if not applied else
               "Applied: each original is removed only after its copy matched byte for byte (the journal "
               "records the outcome).", len(originals), WS_DIR,
               len(outside)), ""]
    out += ["- `%s` -> `legacy-v1/%s`" % (o, o) for o in originals]
    if outside:
        out += ["", "Left in place (copied, not moved):", ""] + ["- `%s`" % o for o in outside]
    out += ["", "## Where each file went", "", "| Source | Destinations |", "|---|---|"]
    dests = {}
    for src, dst in plan.copies:
        dests.setdefault(src, []).append(dst)
    for title, _, src in plan.docs:
        dests.setdefault(src, []).append("doc: %s" % title)
    for title, _, src in plan.decisions:
        dests.setdefault(src, []).append("decision: %s" % title)
    for t in plan.tasks:
        dests.setdefault(t["source"].split(":")[0], []).append("tasks")
    for when, who, key, text, src in plan.journal:
        dests.setdefault(src.split(":")[0], []).append("journal")
    for src, _ in plan.sources:
        ds = sorted(set(dests.get(src, [])), key=lambda x: (x.startswith("legacy"), x))
        out.append("| `%s` | %s |" % (src, "; ".join("`%s`" % d for d in ds)))
    out += ["", "## Lines kept only in legacy-v1", "",
            "Every original file is copied unchanged to `legacy-v1/`. These non-empty lines were not placed anywhere "
            "else; read them to decide whether anything is missing.", ""]
    total = 0
    for src, _ in plan.sources:
        un = plan.cov.unused(src)
        if un:
            total += len(un)
            out.append("**%s**" % src)
            out.append("")
            out += ["- line %d: %s" % (i, l.strip()[:160]) for i, l in un]
            out.append("")
    if not total:
        out.append("None.")
    return "\n".join(out) + "\n"


def cmd_migrate(args):
    project = Path(args.project or os.getcwd()).resolve()
    plan = MigrationPlan(project).build()
    if args.apply:
        if args.preview:
            raise AwError("use either --preview DIR (dry run) or --apply (in place), not both")
        return apply_migration(plan)
    if not args.preview:
        raise AwError("give --preview DIR for a dry run, or --apply to migrate in place")
    preview = Path(args.preview).resolve()
    if preview == project or project in preview.parents:
        raise AwError("the preview folder must be outside the project")
    if preview.exists() and any(preview.iterdir()):
        raise AwError("preview folder %s is not empty" % preview)
    report, ws = write_migration(plan, preview, apply=False)
    problems = validate(ws)
    print("preview written to %s" % ws.ws)
    print("report: %s" % (ws.ws / "MIGRATION.md"))
    print("%d tasks, %d docs, %d decisions, %d journal lines, %d files copied"
          % (len(plan.tasks), len(plan.docs), len(plan.decisions), len(plan.journal), len(plan.copies)))
    for p in problems:
        print("PROBLEM %s" % p)
    return 1 if problems else 0


def apply_migration(plan):
    """Migrate in place. Originals inside the workspace are removed only after every check passes."""
    project = plan.project
    state, _ = detect_format(project)
    if state != "format1":
        raise AwError("%s is not a format 1 workspace (state: %s); nothing to apply" % (project, state))
    sources = sorted({src for src, dst in plan.copies if dst == "legacy-v1/" + src})
    before = {src: hashlib.sha256((project / src).read_bytes()).hexdigest() for src in sources}
    originals = [s for s in sources if s.startswith(WS_DIR + "/")]
    report, ws = write_migration(plan, project, apply=True)
    # checks before anything is removed
    problems = []
    for src, digest in before.items():
        copy = ws.ws / "legacy-v1" / src
        if not copy.exists() or hashlib.sha256(copy.read_bytes()).hexdigest() != digest:
            problems.append("legacy-v1 copy differs from the original: %s" % src)
        if hashlib.sha256((project / src).read_bytes()).hexdigest() != digest:
            problems.append("original was overwritten during migration: %s" % src)
    problems += validate(ws)
    if problems:
        ws.journal("migration", "aw", "workspace", "migration stopped before removing originals: %d problem(s)"
                   % len(problems))
        for pr in problems:
            print("PROBLEM %s" % pr)
        raise AwError("checks failed; no original was removed. The new files sit next to the originals; "
                      "every original is unchanged and also copied in legacy-v1/.")
    # move: the verified copy stays in legacy-v1/, the original goes
    dirs = set()
    for src in originals:
        path = project / src
        path.unlink()
        dirs.update(p for p in path.parents if ws.ws in p.parents)
    for d in sorted(dirs, key=lambda p: len(p.parts), reverse=True):
        if d.is_dir() and not any(d.iterdir()):
            d.rmdir()
    ws.journal("migration", "aw", "workspace", "%d originals moved into legacy-v1/ after byte-for-byte checks"
               % len(originals))
    ws.update_snapshot()
    problems = validate(ws)
    print("migrated in place: %s" % ws.ws)
    print("report: %s" % (ws.ws / "MIGRATION.md"))
    print("%d tasks, %d docs, %d decisions, %d journal lines; %d originals moved into legacy-v1/"
          % (len(plan.tasks), len(plan.docs), len(plan.decisions), len(plan.journal), len(originals)))
    for p in problems:
        print("PROBLEM %s" % p)
    return 1 if problems else 0


# --------------------------------------------------------------------------- harness hooks


HOOK_SUBJECT = re.compile(r"^\s*\[?([A-Za-z]+-\d+(?:\.\d+)*)\]?\b")
CLAUDE_HOOK_EVENTS = ("session-start", "pre-tool", "post-tool", "stop")
OPENCODE_HOOK_EVENTS = ("session-start", "status", "todo-before", "todo-after")
OMP_HOOK_EVENTS = ("session-start", "status", "todo-apply", "todo-replace")


def _quiet_call(argv):
    """Run an aw command in-process; return (exit code, stdout, stderr)."""
    import io
    import contextlib
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            code = main(argv)
        except SystemExit as e:
            code = e.code if isinstance(e.code, int) else 1
    return code, out.getvalue(), err.getvalue()


def _hook_map(ws, harness):
    path = ws.meta / "harness" / ("%s.json" % harness)
    return path, read_state(path)


SHORT_FORMAT_WARNING = {
    "unmarked": "aw: workspace has no format number; aw will not write until it is marked (see aw check)",
    "older": "aw: workspace format %s is older than aw; migrate it with aw migrate",
    "newer": "aw: workspace format %s is newer than this aw; update aw on this machine",
}


def session_context(ws, who, harness, list_hint):
    """Return (line shown to the user, context for the agent)."""
    state, fmt = detect_format(ws.root)
    if state != "current":
        return ("\u26a0 " + SHORT_FORMAT_WARNING.get(state, "aw: workspace state %s" % state).replace("%s", str(fmt)),
                "agents-workspace: " + format_problem(state, fmt, ws.ws))
    sync = sync_problems(ws)
    if sync:
        return ("\u26a0 aw: %d sync conflict(s) in the workspace (copied or synced between machines); "
                "aw will not write until they are fixed: run aw check" % len(sync),
                "agents-workspace: the workspace has sync conflicts, so aw refuses writes. Tell the user; do not "
                "edit the files yourself unless asked.\n" + "\n".join(sync_report(ws)))
    host = other_host_note(ws)
    code, out, err = _quiet_call(["round", "--by", who, "--harness", harness])
    lines = [l for l in out.splitlines()[1:] if l.strip() and l.strip() != "none" and not l.startswith("NOTE ")]
    final = ws.statuses()[-1]
    tasks = [fm for p, fm, _ in ws.load_tasks().values() if "archive" not in p.parts]
    open_ = [fm for fm in tasks if fm.get("status") != final]
    active = [fm for fm in open_ if fm.get("status") == "In Progress"]
    inbox = [fm for fm in open_ if USER_HANDLE in (fm.get("assignee") or [])]
    msg = ["This project has an agents workspace (%s). Load the agents-workspace skill before you create, "
           "change or finish tasks; record every change with aw (--by %s --harness %s)." % (ws.ws, who, harness),
           "Open tasks: %d; in progress: %d; waiting on the user: %d (aw list --owner user)."
           % (len(open_), len(active), len(inbox))]
    for fm in active[:8]:
        msg.append("  in progress: %s %s (%s)" % (fm["id"], fm.get("title", ""),
                                                 ",".join(fm.get("assignee") or []) or "unassigned"))
    if lines:
        shown = lines[-15:]
        msg.append("Changes since %s's last round (%d, last %d shown):" % (who, len(lines), len(shown)))
        msg += ["  " + l.strip() for l in shown]
    else:
        msg.append("No changes since %s's last round." % who)
    msg.append(list_hint)
    if code not in (0, None) and err.strip():
        msg.append("aw round reported: " + err.strip())
    line = "aw: %d open \u00b7 %d in progress \u00b7 %d waiting on you" % (len(open_), len(active), len(inbox))
    if lines:
        line += " \u00b7 %d change%s since %s's last round" % (len(lines), "" if len(lines) == 1 else "s", who)
    if host:
        line += "\n\u26a0 aw: " + host
        msg.append("Note: this workspace was " + host + ". Mention it to the user before you change tasks.")
    return line, "\n".join(msg)


CLAUDE_LIST_HINT = ("Task list: add only the aw tasks you work on in this session, subject starting with the ID "
                    "(\"TASK-12 Fit the curve\"). Marking one completed is refused until aw records it as Done.")
OPENCODE_LIST_HINT = ("Todo list (todowrite): add only the aw tasks you work on in this session, content starting "
                      "with the ID (\"TASK-12 Fit the curve\"). Setting one in_progress sets it In Progress in aw; "
                      "marking one completed is refused until aw records it as Done.")


def claude_session_start(ws, data, who):
    return session_context(ws, who, "claude-code", CLAUDE_LIST_HINT)


def status_line(ws):
    """Read-only one-line summary (no round, nothing written)."""
    state, fmt = detect_format(ws.root)
    if state != "current":
        return "\u26a0 " + SHORT_FORMAT_WARNING.get(state, "aw: workspace state %s" % state).replace("%s", str(fmt))
    sync = sync_problems(ws)
    if sync:
        return "\u26a0 aw: %d sync conflict(s); run aw check" % len(sync)
    final = ws.statuses()[-1]
    open_ = [fm for p, fm, _ in ws.load_tasks().values() if "archive" not in p.parts and fm.get("status") != final]
    active = [fm for fm in open_ if fm.get("status") == "In Progress"]
    inbox = [fm for fm in open_ if USER_HANDLE in (fm.get("assignee") or [])]
    return "aw: %d open \u00b7 %d in progress \u00b7 %d waiting on you" % (len(open_), len(active), len(inbox))


def done_refusal(ws, tid, who, harness, item="item"):
    try:
        _, fm, _ = ws.get_task(tid)
    except AwError:
        return None
    final = ws.statuses()[-1]
    if fm.get("status") == final:
        return None
    return ("%s is %s in aw, not %s. Record it first: tick its acceptance criteria (aw set %s --check-ac N), "
            "write the summary (--summary \"...\"), then aw set %s -s %s --by %s --harness %s. "
            "Then mark this %s completed." % (tid, fm.get("status"), final, tid, tid, final, who, harness, item))


def opencode_todo_ids(ws, todos):
    """[(aw id, todo status)] for todowrite items whose content starts with an aw task ID."""
    out = []
    for t in todos or []:
        if not isinstance(t, dict):
            continue
        m = HOOK_SUBJECT.match(str(t.get("content") or ""))
        if m:
            out.append((normalise_id(m.group(1), ws.prefix()), str(t.get("status") or "")))
    return out


def opencode_todo_before(ws, data, who):
    refusals = []
    for tid, status in opencode_todo_ids(ws, (data.get("input") or {}).get("todos")):
        if status == "completed":
            r = done_refusal(ws, tid, who, "opencode", "todo")
            if r:
                refusals.append(r)
    return " ".join(refusals) or None


def opencode_todo_after(ws, data, who):
    notes = []
    for tid, status in opencode_todo_ids(ws, (data.get("input") or {}).get("todos")):
        try:
            _, fm, _ = ws.get_task(tid)
        except AwError:
            notes.append("%s is not an aw task." % tid)
            continue
        if status == "in_progress" and fm.get("status") not in ("In Progress", ws.statuses()[-1]):
            code, out, err = _quiet_call(["set", tid, "-s", "In Progress", "--by", who, "--harness", "opencode",
                                          "-m", "started from the opencode todo list"])
            notes.append(("aw: %s set to In Progress." % tid) if code == 0 else ("aw: %s" % err.strip()))
    return notes


def claude_pre_tool(ws, data, who):
    """Refuse to tick off a TASK-… item until aw records it as Done. Returns a refusal text or None."""
    if data.get("tool_name") != "TaskUpdate":
        return None
    inp = data.get("tool_input") or {}
    if inp.get("status") != "completed":
        return None
    hid = str(inp.get("taskId") or inp.get("id") or inp.get("task_id") or "")
    _, mapping = _hook_map(ws, "claude-code")
    tid = (mapping.get(data.get("session_id", "")) or {}).get(hid)
    if not tid:
        return None
    return done_refusal(ws, tid, who, "claude-code")


def claude_post_tool(ws, data, who):
    name = data.get("tool_name")
    inp = data.get("tool_input") or {}
    resp = data.get("tool_response") or {}
    session = data.get("session_id", "")
    if name == "TaskCreate":
        m = HOOK_SUBJECT.match(str(inp.get("subject") or ""))
        hid = str(((resp.get("task") or {}) if isinstance(resp, dict) else {}).get("id") or "")
        if not m or not hid:
            return None
        tid = normalise_id(m.group(1), ws.prefix())
        try:
            ws.get_task(tid)
        except AwError:
            return "%s is not an aw task. Create it with aw new first, or drop the ID from the subject." % tid
        with ws.lock():
            path, mapping = _hook_map(ws, "claude-code")
            mapping.setdefault(session, {})[hid] = tid
            path.parent.mkdir(parents=True, exist_ok=True)
            atomic_write(path, json.dumps(mapping, indent=1, sort_keys=True))
        return None
    if name == "TaskUpdate" and inp.get("status") == "in_progress":
        hid = str(inp.get("taskId") or inp.get("id") or inp.get("task_id") or "")
        _, mapping = _hook_map(ws, "claude-code")
        tid = (mapping.get(session) or {}).get(hid)
        if not tid:
            return None
        _, fm, _ = ws.get_task(tid)
        if fm.get("status") == "In Progress":
            return None
        code, out, err = _quiet_call(["set", tid, "-s", "In Progress", "--by", who, "--harness", "claude-code",
                                      "-m", "started from the Claude Code task list"])
        return ("aw: %s set to In Progress." % tid) if code == 0 else ("aw could not record it: " + err.strip())
    return None


def claude_stop(ws, data, who):
    edits = direct_edits(ws)
    if edits:
        return ("aw: %d task file(s) were edited outside aw (%s). They are recorded at the next `aw round`."
                % (len(edits), ", ".join(sorted({e[1] for e in edits})[:5])))
    return None


TASKS_COMMAND_MARK = "<!-- agents-workspace /tasks command -->"


def tasks_command(script, harness):
    """Text of the /tasks slash command for Claude Code or opencode."""
    head = ["---", "description: Agents-workspace board (yours first); 'browser' opens the web board, 'stop' stops it, "
                   "'--done' lists Done",
            "argument-hint: [browser|stop|--done]"]
    if harness == "claude-code":
        head.append("allowed-tools: Bash(python3:*)")
    head.append("---")
    body = [TASKS_COMMAND_MARK, "<!-- %s%s -->" % (VERSION_TAG, AW_VERSION), "",
            '!`python3 "%s" board $ARGUMENTS`' % script, "",
            "Show the board above to the user exactly as printed. Do not run other commands, do not change any "
            "task, and add nothing beyond one short line if the output says there is no workspace or a problem."]
    return "\n".join(head + [""] + body) + "\n"


HANDOFF_COMMAND_MARK = "<!-- agents-workspace /hand-off command -->"


def handoff_command(script, harness):
    """Text of the /hand-off slash command for Claude Code or opencode."""
    head = ["---", "description: Hand off this session, with a note on every task touched so anyone can continue"]
    if harness == "claude-code":
        head.append("allowed-tools: Bash(python3:*)")
        run_ = '!`python3 "%s" handoff --by "${AW_AGENT:-claude}" --harness claude-code`' % script
    else:
        run_ = '!`python3 "%s" handoff --harness %s`' % (script, harness)
    head.append("---")
    body = [HANDOFF_COMMAND_MARK, "<!-- %s%s -->" % (VERSION_TAG, AW_VERSION), "", run_, "",
            "Follow the hand-off steps above for this session. Record every change with aw, using your own name as "
            "--by and --harness %s. $ARGUMENTS" % harness]
    return "\n".join(head + [""] + body) + "\n"


def install_tasks_command(path, text, dry_run, added, mark=None, name="/tasks"):
    """Write an aw slash command unless an unrelated file with that name is already there."""
    path = Path(path)
    mark = mark or TASKS_COMMAND_MARK
    if path.exists():
        current = path.read_text(encoding="utf-8")
        if current == text:
            return
        if mark not in current:
            raise AwError("%s exists and is not the aw %s command; rename it or remove it first" % (path, name))
    added.append("%s command in %s (%s)" % (name, path, _change_word(path, "aw %s" % AW_VERSION)))
    if not dry_run:
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(path, text)


CLAUDE_SETTINGS = {
    "env": {"CLAUDE_CODE_ENABLE_TODO_TOOLS": "1"},
    "hooks": {
        "SessionStart": [{"hooks": [{"type": "command", "command": "%s session-start"}]}],
        "PreToolUse": [{"matcher": "TaskUpdate", "hooks": [{"type": "command", "command": "%s pre-tool"}]}],
        "PostToolUse": [{"matcher": "TaskCreate|TaskUpdate",
                         "hooks": [{"type": "command", "command": "%s post-tool"}]}],
        "Stop": [{"hooks": [{"type": "command", "command": "%s stop"}]}],
    },
}


PLUGIN_SCRIPT = "${CLAUDE_PLUGIN_ROOT}/skills/agents-workspace/scripts/aw.py"
PLUGIN_DESCRIPTION = ("Shared, traceable task record for agents and you: the agents-workspace skill, hooks that keep "
                      "Claude Code's task list in step with it, and /aw:tasks and /aw:hand-off.")


def claude_plugin_files():
    """{path in the repo: text} for the Claude Code plugin and its marketplace (the repo root is both)."""
    base = 'python3 "%s" hook claude-code' % PLUGIN_SCRIPT
    hooks = json.loads(json.dumps(CLAUDE_SETTINGS["hooks"]))
    for groups in hooks.values():
        for g in groups:
            for h in g["hooks"]:
                h["command"] = h["command"] % base
    author = {"name": "Morgan Fouesneau", "url": "https://github.com/mfouesneau"}
    plugin = {"name": "aw", "displayName": "aw (agents workspace)", "version": AW_VERSION,
              "description": PLUGIN_DESCRIPTION, "author": author,
              "homepage": "https://github.com/%s" % AW_REPO, "repository": "https://github.com/%s" % AW_REPO,
              "license": "BSD-3-Clause", "keywords": ["tasks", "agents", "backlog", "journal", "hand-off"]}
    market = {"name": "aw", "owner": author,
              "description": "aw: one private, traceable record of tasks, decisions and a journal for every agent "
                             "and harness in a project",
              "plugins": [{"name": "aw", "source": "./", "description": PLUGIN_DESCRIPTION, "version": AW_VERSION,
                          "license": "BSD-3-Clause"}]}
    return {
        ".claude-plugin/plugin.json": json.dumps(plugin, indent=2) + "\n",
        ".claude-plugin/marketplace.json": json.dumps(market, indent=2) + "\n",
        "hooks/hooks.json": json.dumps({"hooks": hooks}, indent=2) + "\n",
        "commands/tasks.md": tasks_command(PLUGIN_SCRIPT, "claude-code"),
        "commands/hand-off.md": handoff_command(PLUGIN_SCRIPT, "claude-code"),
        "bin/aw": ('#!/bin/sh\n# aw on the PATH of Claude Code\'s Bash tool while the aw plugin is enabled (%s%s)\n'
                   'exec python3 "$(dirname "$0")/../skills/agents-workspace/scripts/aw.py" "$@"\n'
                   % (VERSION_TAG, AW_VERSION)),
    }


def install_claude_settings(block, args):
    """Merge the aw hooks and env into a Claude Code settings.json: backup first, only add what is missing."""
    path = Path(os.path.expanduser(args.settings or "~/.claude/settings.json"))
    current = {}
    if path.exists():
        text = path.read_text(encoding="utf-8")
        try:
            current = json.loads(text) if text.strip() else {}
        except ValueError as e:
            raise AwError("%s is not valid JSON (%s); nothing changed" % (path, e))
    merged = json.loads(json.dumps(current))
    added = []
    if any(k.split("@")[0] == "aw" and v for k, v in (current.get("enabledPlugins") or {}).items()):
        # the aw plugin brings the hooks and commands; settings hooks would run every hook twice
        block = {"env": block["env"], "hooks": {}}
        for event in list(merged.get("hooks") or {}):
            groups = []
            for g in merged["hooks"][event] or []:
                hs = [h for h in g.get("hooks") or [] if not ("aw.py" in str(h.get("command", ""))
                                                               and " hook claude-code " in str(h.get("command", "")))]
                if len(hs) != len(g.get("hooks") or []):
                    added.append("removed the %s hook from settings: the aw plugin has it" % event)
                if hs:
                    groups.append(dict(g, hooks=hs))
            if groups:
                merged["hooks"][event] = groups
            else:
                del merged["hooks"][event]
        if "hooks" in merged and not merged["hooks"]:
            del merged["hooks"]
    env = merged.setdefault("env", {})
    for k, v in block["env"].items():
        if k not in env:
            env[k] = v
            added.append("env %s=%s" % (k, v))
    hooks = merged.setdefault("hooks", {}) if block["hooks"] else {}
    for event, groups in block["hooks"].items():
        existing = hooks.setdefault(event, [])
        have = json.dumps(existing)
        for g in groups:
            want = g["hooks"][0]["command"]
            marker = want.split(" hook ", 1)[1]
            if ("hook " + marker) in have:
                for eg in existing:
                    for h in eg.get("hooks") or []:
                        cmd = str(h.get("command") or "")
                        if cmd.endswith(" hook " + marker) and "aw.py" in cmd and cmd != want:
                            h["command"] = want
                            added.append("%s hook now calls %s" % (event, want.split('"')[1]))
                continue
            existing.append(g)
            added.append("%s hook (%s)" % (event, marker))
    script = args.script or str(Path(__file__).resolve())
    cdir = Path(os.path.expanduser(args.commands_dir or "~/.claude/commands"))
    install_tasks_command(cdir / "tasks.md", tasks_command(script, "claude-code"), args.dry_run, added)
    install_tasks_command(cdir / "hand-off.md", handoff_command(script, "claude-code"), args.dry_run, added,
                          HANDOFF_COMMAND_MARK, "/hand-off")
    if not added:
        print("already installed in %s; nothing changed" % path)
        return 0
    if args.dry_run:
        print("would add to %s:" % path)
        for a in added:
            print("  " + a)
        return 0
    if merged != current:
        if path.exists():
            backup = path.with_name(path.name + ".bak-" + _dt.datetime.now().strftime("%Y%m%d-%H%M%S"))
            backup.write_bytes(path.read_bytes())
            print("backup: %s" % backup)
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(path, json.dumps(merged, indent=2) + "\n")
    print("added to %s:" % path)
    for a in added:
        print("  " + a)
    return 0


OPENCODE_PLUGIN_SHARED = """import { spawnSync } from "node:child_process"
import { appendFileSync, statSync } from "node:fs"
import { homedir } from "node:os"
import { dirname, join } from "node:path"
import { fileURLToPath } from "node:url"

// The aw.py that wrote this plugin (so the two always match); AW_SCRIPT overrides it.
const INSTALLED_BY = "__AW_SCRIPT__"
export const AW = process.env.AW_SCRIPT || (INSTALLED_BY.startsWith("__") ? join(homedir(), ".claude", "skills",
  "agents-workspace", "scripts", "aw.py") : INSTALLED_BY)

// Small log next to the plugin (aw-plugin.log), kept under 200 kB; AW_PLUGIN_LOG overrides the path.
let LOG = process.env.AW_PLUGIN_LOG || ""
try {
  if (!LOG) LOG = join(dirname(fileURLToPath(import.meta.url)), "aw-plugin.log")
} catch {
  LOG = ""
}
export function log(...parts: unknown[]) {
  if (!LOG) return
  try {
    if ((statSync(LOG, { throwIfNoEntry: false })?.size ?? 0) > 200000) return
    const text = parts.map((p) => (typeof p === "string" ? p : JSON.stringify(p))).join(" ")
    appendFileSync(LOG, new Date().toISOString() + " " + text + "\\n")
  } catch {
    // logging must never break opencode
  }
}

// Run `aw hook opencode <event>` with a JSON payload. Never throws.
export function aw(event: string, payload: Record<string, unknown>) {
  try {
    const r = spawnSync("python3", [AW, "hook", "opencode", event], {
      input: JSON.stringify(payload),
      encoding: "utf8",
      timeout: 15000,
    })
    const res = { code: r.status ?? 0, out: r.stdout || "", err: r.stderr || (r.error ? String(r.error) : "") }
    if (res.err || res.code) log("aw", event, "cwd=" + String(payload.cwd), "code=" + res.code, res.err.slice(0, 300))
    return res
  } catch (e) {
    log("aw", event, "failed", String(e))
    return { code: 0, out: "", err: String(e) }
  }
}

export function parse(text: string): Record<string, any> {
  try {
    return JSON.parse(text || "{}")
  } catch {
    return {}
  }
}

// The project folder: from the event when it says, else from where the plugin was loaded.
export function folderOf(...sources: any[]): string {
  for (const s of sources) {
    if (!s) continue
    for (const v of [s.directory, s.cwd, s.worktree, s.session?.directory, s.location?.directory, s.project?.worktree]) {
      if (typeof v === "string" && v) return v
    }
  }
  return process.cwd()
}
"""

OPENCODE_PLUGIN_SERVER = """// agents-workspace (aw) bridge for opencode V2. Written by `aw hook opencode plugin`. aw-version: __AW_VERSION__
// - first model call of a session: aw round, then the workspace summary is added to the system prompt
// - todowrite: a TASK-... todo marked completed is refused until aw records the task as Done
// - todowrite: a TASK-... todo set in_progress sets the aw task In Progress
// - shell commands get AW_HARNESS=opencode, so aw records the harness even without --harness
// No import from opencode's plugin package: the default export is a plain { id, setup } object,
// like other local plugins, so it loads whatever the package is called in this opencode version.
import { aw, folderOf, log, parse } from "./aw-shared"

function agentName(agent: any): string {
  if (!agent) return ""
  if (typeof agent === "string") return agent
  return String(agent.name ?? agent.id ?? "")
}

export default {
  id: "agents-workspace",
  async setup(ctx: any) {
    log("setup", { location: ctx?.location, cwd: process.cwd(), hooks: Object.keys(ctx ?? {}) })
    const summaries = new Map<string, string>()
    let lastAgent = ""
    let lastFolder = ""
    let lastTodoInput: unknown = undefined

    try {
      await ctx.session.hook("context", (event: any) => {
        const name = agentName(event.agent)
        if (name) lastAgent = name
        const sid = String(event.sessionID ?? "")
        if (!summaries.has(sid)) {
          lastFolder = folderOf(event, ctx)
          const r = aw("session-start", { cwd: lastFolder, agent: lastAgent })
          const text = parse(r.out).context || ""
          summaries.set(sid, text)
          log("context", { sessionID: sid, agent: lastAgent, folder: lastFolder, keys: Object.keys(event ?? {}),
                           system: Array.isArray(event?.system) ? "array" : typeof event?.system, chars: text.length })
        }
        const text = summaries.get(sid)
        if (text && Array.isArray(event.system)) event.system.push({ type: "text", text })
      })
    } catch (e) {
      log("session.hook(context) failed", String(e))
    }

    try {  // aw commands the agents run record the harness without --harness
      await ctx.shell.hook("create.before", (event: any) => {
        if (event?.env && !event.env.AW_HARNESS) event.env.AW_HARNESS = "opencode"
      })
    } catch (e) {
      log("shell.hook failed", String(e))
    }

    try {
      await ctx.tool.hook("execute.before", (event: any) => {
        if (event.tool !== "todowrite") return
        lastTodoInput = event.input
        const r = aw("todo-before", { cwd: folderOf(event, { directory: lastFolder }, ctx), agent: lastAgent,
                                      input: event.input })
        if (r.code === 2) throw new Error(r.err.trim())
      })
      await ctx.tool.hook("execute.after", (event: any) => {
        if (event.tool !== "todowrite" || event.status === "error") return
        aw("todo-after", { cwd: folderOf(event, { directory: lastFolder }, ctx), agent: lastAgent,
                           input: event.input ?? lastTodoInput })
      })
    } catch (e) {
      log("tool.hook failed", String(e))
    }
  },
}
"""

OPENCODE_PLUGIN_TUI = """// agents-workspace (aw) status toast for the opencode terminal UI. Written by `aw hook opencode plugin`. aw-version: __AW_VERSION__
import { aw, folderOf, log, parse } from "./aw-shared"

export default {
  id: "agents-workspace.tui",
  setup(context: any) {
    try {
      const folder = folderOf(context, context?.project, context?.app)
      const line: string = parse(aw("status", { cwd: folder }).out).line || ""
      log("tui", { folder, keys: Object.keys(context ?? {}), line })
      if (line) context.ui.toast.show({ message: line, variant: line.startsWith("\\u26a0") ? "warning" : "info" })
    } catch (e) {
      log("tui failed", String(e))
    }
  },
}
"""

OPENCODE_PLUGIN_FILES = {"index.ts": OPENCODE_PLUGIN_SERVER.replace("__AW_VERSION__", AW_VERSION),
                         "tui.ts": OPENCODE_PLUGIN_TUI.replace("__AW_VERSION__", AW_VERSION),
                         "aw-shared.ts": OPENCODE_PLUGIN_SHARED.replace("__AW_SCRIPT__",
                                                                       str(Path(__file__).resolve()))}


def jsonc_load(text):
    """Parse JSONC (comments, trailing commas) without changing the text."""
    out, i, n, in_str = [], 0, len(text), False
    while i < n:
        c = text[i]
        if in_str:
            out.append(c)
            if c == "\\":
                out.append(text[i + 1:i + 2])
                i += 2
                continue
            if c == '"':
                in_str = False
            i += 1
            continue
        if c == '"':
            in_str = True
            out.append(c)
            i += 1
        elif text.startswith("//", i):
            j = text.find("\n", i)
            i = n if j < 0 else j
        elif text.startswith("/*", i):
            j = text.find("*/", i + 2)
            i = n if j < 0 else j + 2
        else:
            out.append(c)
            i += 1
    cleaned = re.sub(r",(\s*[}\]])", r"\1", "".join(out))
    return json.loads(cleaned)


def _top_level_key(text, key):
    """Offset just after the opening bracket of a top-level key's value, or None."""
    depth, i, n, in_str = 0, 0, len(text), False
    while i < n:
        c = text[i]
        if in_str:
            if c == "\\":
                i += 2
                continue
            if c == '"':
                in_str = False
            i += 1
            continue
        if text.startswith("//", i):
            j = text.find("\n", i)
            i = n if j < 0 else j
            continue
        if text.startswith("/*", i):
            j = text.find("*/", i + 2)
            i = n if j < 0 else j + 2
            continue
        if c == '"':
            if depth == 1:
                m = re.match(r'"%s"\s*:\s*([\[{])' % re.escape(key), text[i:])
                if m:
                    return i + m.end()
            in_str = True
        elif c in "{[":
            depth += 1
        elif c in "}]":
            depth -= 1
        i += 1
    return None


OPENCODE_PLUGIN_MARK = "/plugins/aw"


def install_opencode(args):
    """Write the plugin next to the config and add experimental.todo and the plugin entry (text edit)."""
    path = Path(os.path.expanduser(args.config or "~/.config/opencode/opencode.jsonc"))
    if not path.exists() and path.suffix == ".jsonc" and path.with_suffix(".json").exists():
        path = path.with_suffix(".json")
    text = path.read_text(encoding="utf-8") if path.exists() else "{\n}\n"
    try:
        cfg = jsonc_load(text)
    except ValueError as e:
        raise AwError("%s is not valid JSONC (%s); nothing changed" % (path, e))
    plugin_dir = Path(os.path.expanduser(args.dir)) if args.dir else path.parent / "plugins" / "aw"
    new, added = text, []
    if (cfg.get("experimental") or {}).get("todo") is not True:
        at = _top_level_key(new, "experimental")
        if at is None:
            at = new.index("{") + 1
            new = new[:at] + '\n  "experimental": { "todo": true },' + new[at:]
        elif "todo" in (cfg.get("experimental") or {}):
            raise AwError("experimental.todo is set to %r in %s; change it to true by hand"
                          % (cfg["experimental"]["todo"], path))
        else:
            new = new[:at] + '\n    "todo": true,' + new[at:]
        added.append("experimental.todo = true")
    # opencode discovers <config dir>/plugins/<name>/index.ts and tui.ts by itself; an extra entry in
    # "plugins" would load the plugin twice. Only an explicit --plugin-ref adds an entry.
    entries = [e for e in (cfg.get("plugins") or []) if isinstance(e, str)]
    ours = [e for e in entries if e.rstrip("/").endswith(OPENCODE_PLUGIN_MARK)]
    auto = plugin_dir.resolve().parent == (path.parent / "plugins").resolve()
    ref = args.plugin_ref or (None if auto else str(plugin_dir.resolve()))
    for e in ours:
        if e == ref:
            continue
        m = re.search(r'\n[ \t]*%s,?[ \t]*(?=\n)' % re.escape(json.dumps(e)), new)
        if not m:
            raise AwError("could not remove the old plugin entry %s from %s; nothing changed" % (e, path))
        new = new[:m.start()] + new[m.end():]
        added.append("removed plugin entry %s (the folder is found automatically)" % e)
    if ref and ref not in entries:
        at = _top_level_key(new, "plugins")
        if at is None:
            at = new.index("{") + 1
            new = new[:at] + "\n  \"plugins\": [%s]," % json.dumps(ref) + new[at:]
        else:
            new = new[:at] + "\n    %s," % json.dumps(ref) + new[at:]
        added.append("plugins += %s" % ref)
    check = jsonc_load(new)
    if check.get("experimental", {}).get("todo") is not True or (ref and ref not in check.get("plugins", [])) \
            or any(e.rstrip("/").endswith(OPENCODE_PLUGIN_MARK) and e != ref for e in check.get("plugins") or []):
        raise AwError("could not edit %s safely; nothing changed" % path)
    install_tasks_command(path.parent / "commands" / "tasks.md",
                          tasks_command(str(Path(__file__).resolve()), "opencode"), args.dry_run, added)
    install_tasks_command(path.parent / "commands" / "hand-off.md",
                          handoff_command(str(Path(__file__).resolve()), "opencode"), args.dry_run, added,
                          HANDOFF_COMMAND_MARK, "/hand-off")
    files_same = all((plugin_dir / k).exists() and (plugin_dir / k).read_text(encoding="utf-8") == v
                     for k, v in OPENCODE_PLUGIN_FILES.items())
    if not files_same:
        added.append("plugin files in %s (%s)" % (plugin_dir, _change_word(plugin_dir / "index.ts", "aw %s" % AW_VERSION)))
    if not added:
        print("already installed in %s; nothing changed" % path)
        return 0
    if args.dry_run:
        print("would change %s:" % path)
        for a in added:
            print("  " + a)
        return 0
    if not files_same:
        plugin_dir.mkdir(parents=True, exist_ok=True)
        for name, body in OPENCODE_PLUGIN_FILES.items():
            atomic_write(plugin_dir / name, body)
    if new != text:
        if path.exists():
            backup = path.with_name(path.name + ".bak-" + _dt.datetime.now().strftime("%Y%m%d-%H%M%S"))
            backup.write_bytes(path.read_bytes())
            print("backup: %s" % backup)
        atomic_write(path, new)
    print("changed %s:" % path)
    for a in added:
        print("  " + a)
    return 0


OMP_LIST_HINT = ("Todo list (todo tool): add only the aw tasks you work on in this session, task text (or its "
                 "phase name) starting with the ID (\"TASK-12 Fit the curve\"). Starting one sets it In Progress in aw; marking one done "
                 "is refused until aw records it as Done. The user's own /todo edits are recorded in aw for them.")


def _task_statuses(ws, phases):
    """{aw id: status} from omp phases. A task's ID comes from its own text, else from its phase name
    (`/todo append TASK-12 text` makes TASK-12 the phase). Several todos on one ID: in_progress if any is,
    completed only when all are, abandoned when all are abandoned."""
    seen = {}
    for ph in phases or []:
        if not isinstance(ph, dict):
            continue
        pm = HOOK_SUBJECT.match(str(ph.get("name") or ""))
        for t in ph.get("tasks") or []:
            if not isinstance(t, dict):
                continue
            m = HOOK_SUBJECT.match(str(t.get("content") or "")) or pm
            if m:
                seen.setdefault(normalise_id(m.group(1), ws.prefix()), []).append(str(t.get("status") or ""))
    out = {}
    for tid, sts in seen.items():
        if "in_progress" in sts:
            out[tid] = "in_progress"
        elif all(x == "completed" for x in sts):
            out[tid] = "completed"
        elif all(x == "abandoned" for x in sts):
            out[tid] = "abandoned"
        elif all(x in ("completed", "abandoned") for x in sts):
            out[tid] = "completed"
        else:
            out[tid] = "pending"
    return out


def omp_todo_apply(ws, data, who):
    """Veto for the agent's todo changes: a TASK item newly completed must be Done in aw."""
    before = _task_statuses(ws, data.get("previous"))
    refusals = []
    for tid, status in _task_statuses(ws, data.get("next")).items():
        if status == "completed" and before.get(tid) != "completed":
            r = done_refusal(ws, tid, who, "omp", "todo")
            if r:
                refusals.append(r)
    return " ".join(refusals) or None


def omp_todo_replace(ws, data, who):
    """Record committed todo changes in aw. by='user' for /todo edits, else the agent."""
    if data.get("previous") is None:
        return []
    by_user = data.get("by") == "user"
    actor_name = "user" if by_user else who
    before = _task_statuses(ws, data.get("previous"))
    final = ws.statuses()[-1]
    notes = []
    for tid, status in _task_statuses(ws, data.get("phases")).items():
        if before.get(tid) == status:
            continue
        try:
            _, fm, body = ws.get_task(tid)
        except AwError:
            notes.append("%s is not an aw task." % tid)
            continue
        cur = fm.get("status")
        argv = None
        if status == "in_progress" and cur not in ("In Progress", final):
            argv = ["set", tid, "-s", "In Progress", "-m", "started from the omp todo list"]
        elif status == "completed" and by_user and cur != final:
            argv = ["set", tid, "-s", final, "-m", "marked done by the user in the omp todo list"]
            if not get_section(body, "FINAL_SUMMARY"):
                argv[4:4] = ["--summary", "Marked done by the user in the omp todo list."]
        elif status == "abandoned" and by_user:
            argv = ["comment", tid, "dropped from the omp todo list by the user"]
        if argv:
            code, out, err = _quiet_call(argv + ["--by", actor_name, "--harness", "omp"])
            notes.append(("aw: %s %s" % (tid, argv[0])) if code == 0 else ("aw: %s" % err.strip()))
    return notes


def omp_hook(args):
    """oh-my-pi extension bridge: JSON on stdin, JSON on stdout; exit 2 with a reason to refuse a todo change."""
    if args.event == "install":
        return install_omp(args)
    if args.event == "uninstall":
        return uninstall_hook("omp", args)
    if args.event not in OMP_HOOK_EVENTS:
        raise AwError("omp events: %s, install, uninstall" % ", ".join(OMP_HOOK_EVENTS))
    try:
        raw = sys.stdin.read()
        data = json.loads(raw) if raw.strip() else {}
        if data.get("cwd"):
            os.chdir(data["cwd"])
        try:
            ws = Workspace.find()
        except AwError as e:
            if args.event in ("session-start", "status") and "format 1" in str(e):
                print(json.dumps({"line": "⚠ aw: this project has an older agents workspace (format 1); aw "
                                          "will not write to it until it is migrated", "context": str(e)}))
            return 0
        who = str(data.get("agent") or os.environ.get("AW_AGENT") or "omp")
        if args.event == "status":
            print(json.dumps({"line": status_line(ws)}))
        elif args.event == "session-start":
            line, context = session_context(ws, who, "omp", OMP_LIST_HINT)
            print(json.dumps({"line": line, "context": context}))
        elif args.event == "todo-apply":
            refusal = omp_todo_apply(ws, data, who)
            if refusal:
                print(refusal, file=sys.stderr)
                return 2
        elif args.event == "todo-replace":
            print(json.dumps({"notes": omp_todo_replace(ws, data, who)}))
    except Exception as e:  # never break the session
        print("aw hook: %s" % e, file=sys.stderr)
        return 0
    return 0


OMP_EXTENSION = """// agents-workspace (aw) extension for oh-my-pi. Written by `aw hook omp install`. aw-version: __AW_VERSION__
// - session start: footer status line; first prompt of a session: aw round, summary added to the system prompt
// - todo backend "aw" (todo.backend: aw): an agent's TASK-... todo marked done is refused until aw says Done;
//   committed changes, the user's /todo edits included, are recorded in aw
// - /tasks: the board in the transcript (no model call); /tasks browser | stop: Backlog.md web board
import { aw, board, handoffList, log, parse } from "./aw-shared"

export default function (pi: any) {
  log("loaded", { todoBackend: typeof pi.registerTodoBackend === "function", cwd: process.cwd() })
  const summaries = new Map<string, string>()
  const lastList = new Map<string, string>()
  let pendingAgentList = ""

  const sid = (ctx: any) => {
    try {
      return String(ctx?.sessionManager?.getSessionId?.() ?? "")
    } catch {
      return ""
    }
  }
  const refreshStatus = (ctx: any) => {
    const line: string = parse(aw("status", { cwd: ctx.cwd }).out).line || ""
    try {
      ctx.ui?.setStatus?.("aw", line || undefined)
      if (line.startsWith("\\u26a0")) ctx.ui?.notify?.(line, "warning")
    } catch (e) {
      log("status failed", String(e))
    }
  }

  pi.on("session_start", async (_event: any, ctx: any) => refreshStatus(ctx))

  pi.on("before_agent_start", async (event: any, ctx: any) => {
    if (event?.reason && event.reason !== "prompt") return
    const id = sid(ctx)
    if (!summaries.has(id)) {
      summaries.set(id, parse(aw("session-start", { cwd: ctx.cwd }).out).context || "")
      log("context", { session: id, cwd: ctx.cwd, chars: summaries.get(id)!.length })
    }
    const text = summaries.get(id)
    if (text) return { systemPrompt: [...(event.systemPrompt || []), text] }
  })

  if (typeof pi.registerTodoBackend === "function") {
    pi.registerTodoBackend({
      id: "aw",
      label: "agents-workspace (aw)",
      description: "Records TASK-... todos in the project's .agents-workspace",
      apply(change: any, ctx: any) {
        const r = aw("todo-apply", { cwd: ctx?.cwd, previous: change.previous, next: change.next })
        log("apply", { op: change?.op, cwd: ctx?.cwd, refused: r.code === 2 })
        if (r.code === 2) return { block: true, reason: r.err.trim().split("\\n").join(" ") }
        pendingAgentList = JSON.stringify(change.next)
      },
      replace(phases: any, ctx: any) {
        const id = sid(ctx)
        const now = JSON.stringify(phases)
        const prev = lastList.has(id) ? JSON.parse(lastList.get(id)!) : null
        const by = now === pendingAgentList ? "agent" : "user"
        pendingAgentList = ""
        lastList.set(id, now)
        const r = aw("todo-replace", { cwd: ctx?.cwd, previous: prev, phases, by })
        log("replace", { session: id, cwd: ctx?.cwd, by, baseline: prev === null, phases, notes: parse(r.out).notes,
                         code: r.code })
        refreshStatus(ctx)
      },
    })
  } else {
    log("this omp has no todo backends (needs 19.2.0 or later); todos are not mirrored")
  }

  pi.registerCommand("hand-off", {
    description: "Hand off this session, with a note on every task touched so anyone can continue",
    handler: async (args: string, ctx: any) => {
      const who = process.env.AW_AGENT || "omp"
      const r = handoffList(ctx.cwd, who)
      const text = (r.out || r.err || "aw: no output").trim()
      await pi.sendUserMessage(text + "\\n\\nFollow the hand-off steps above for this session. Record every change with aw, " +
        "--by " + who + " --harness omp. " + String(args || ""))
    },
  })

  pi.registerCommand("tasks", {
    description: "Agents-workspace board (yours first); 'browser' opens the web board, 'stop' stops it, '--done' lists Done",
    handler: async (args: string, ctx: any) => {
      const r = board(ctx.cwd, String(args || "").trim())
      const text = (r.out || r.err || "aw: no output").trim()
      if (/^(browser|stop)\\b/.test(String(args || "").trim())) {
        ctx.ui?.notify?.(text, r.code ? "error" : "info")
      } else {
        pi.sendMessage({ customType: "aw-board", content: text, display: true })
      }
    },
  })
}
"""

OMP_SHARED_EXTRA = """
// `aw handoff` for this session (read-only), run in the project folder.
export function handoffList(cwd: string, who: string) {
  try {
    const r = spawnSync("python3", [AW, "handoff", "--by", who, "--harness", "omp"], { cwd, encoding: "utf8", timeout: 30000 })
    return { code: r.status ?? 0, out: r.stdout || "", err: r.stderr || (r.error ? String(r.error) : "") }
  } catch (e) {
    return { code: 1, out: "", err: String(e) }
  }
}

// `aw board [args]` (read-only, or the browser/stop actions), run in the project folder.
export function board(cwd: string, args: string) {
  try {
    const r = spawnSync("python3", [AW, "board", ...args.split(/\\s+/).filter(Boolean)], {
      cwd, encoding: "utf8", timeout: 30000,
    })
    return { code: r.status ?? 0, out: r.stdout || "", err: r.stderr || (r.error ? String(r.error) : "") }
  } catch (e) {
    return { code: 1, out: "", err: String(e) }
  }
}
"""


def omp_files():
    shared = OPENCODE_PLUGIN_SHARED.replace("__AW_SCRIPT__", str(Path(__file__).resolve()))
    shared = shared.replace('[AW, "hook", "opencode", event]', '[AW, "hook", "omp", event]')
    return {"index.ts": OMP_EXTENSION.replace("__AW_VERSION__", AW_VERSION), "aw-shared.ts": shared + OMP_SHARED_EXTRA}


def install_omp(args):
    """Extension and todo.backend: aw in ~/.omp/agent (backup first; idempotent)."""
    agent_dir = Path(os.path.expanduser(args.agent_dir or "~/.omp/agent"))
    added = []
    ext_dir = agent_dir / "extensions" / "aw"
    files = omp_files()
    if not all((ext_dir / k).exists() and (ext_dir / k).read_text(encoding="utf-8") == v for k, v in files.items()):
        added.append("extension in %s (%s)" % (ext_dir, _change_word(ext_dir / "index.ts", "aw %s" % AW_VERSION)))
    # omp reads ~/.agents/skills itself (`aw install` puts the skill there); a link made by an earlier
    # install in ~/.omp/agent/skills would show the skill twice, so it goes.
    skill_dst = agent_dir / "skills" / "agents-workspace"
    unlink_skill = skill_dst.is_symlink() and (skill_dst / "SKILL.md").exists() and \
        "name: agents-workspace" in (skill_dst / "SKILL.md").read_text(encoding="utf-8")
    if unlink_skill:
        added.append("removed skill link %s (omp reads ~/.agents/skills)" % skill_dst)
    cfg = agent_dir / "config.yml"
    if not cfg.exists() and (agent_dir / "config.yaml").exists():
        cfg = agent_dir / "config.yaml"
    text = cfg.read_text(encoding="utf-8") if cfg.exists() else ""
    new = _yaml_set_todo_backend(text, cfg)
    if new != text:
        added.append("todo.backend: aw in %s" % cfg)
    if not added:
        print("already installed in %s; nothing changed" % agent_dir)
        return 0
    if args.dry_run:
        print("would change %s:" % agent_dir)
        for a in added:
            print("  " + a)
        return 0
    ext_dir.mkdir(parents=True, exist_ok=True)
    for name, body in files.items():
        atomic_write(ext_dir / name, body)
    if unlink_skill:
        skill_dst.unlink()
    if new != text:
        if cfg.exists():
            backup = cfg.with_name(cfg.name + ".bak-" + _dt.datetime.now().strftime("%Y%m%d-%H%M%S"))
            backup.write_bytes(cfg.read_bytes())
            print("backup: %s" % backup)
        cfg.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(cfg, new)
    print("changed %s:" % agent_dir)
    for a in added:
        print("  " + a)
    return 0


def _yaml_set_todo_backend(text, path):
    """Set todo.backend: aw with a minimal text edit; refuse anything ambiguous."""
    lines = text.splitlines()
    flat = [i for i, l in enumerate(lines) if re.match(r"^todo\.backend\s*:", l)]
    if flat:
        val = lines[flat[0]].split(":", 1)[1].strip().strip("\"'")
        if val == "aw":
            return text
        if val not in ("", "native"):
            raise AwError("%s sets todo.backend to %r; change it to aw by hand if you want aw" % (path, val))
        lines[flat[0]] = "todo.backend: aw"
        return "\n".join(lines) + "\n"
    top = [i for i, l in enumerate(lines) if re.match(r"^todo\s*:\s*(#.*)?$", l)]
    if not top:
        if re.search(r"(?m)^todo\s*:", text):
            raise AwError("%s has an inline 'todo:' value; add 'backend: aw' under it by hand" % path)
        return (text + ("" if text.endswith("\n") or not text else "\n") + "todo:\n  backend: aw\n")
    start = top[0]
    j = start + 1
    indent = None
    while j < len(lines) and (not lines[j].strip() or lines[j].startswith((" ", "\t")) or lines[j].lstrip().startswith("#")):
        m = re.match(r"^(\s+)backend\s*:\s*(.*)$", lines[j])
        if m:
            val = m.group(2).split("#")[0].strip().strip("\"'")
            if val == "aw":
                return text
            if val not in ("", "native"):
                raise AwError("%s sets todo.backend to %r; change it to aw by hand if you want aw" % (path, val))
            lines[j] = "%sbackend: aw" % m.group(1)
            return "\n".join(lines) + "\n"
        if indent is None and lines[j].strip() and not lines[j].lstrip().startswith("#"):
            indent = re.match(r"^(\s+)", lines[j]).group(1)
        j += 1
    lines.insert(start + 1, "%sbackend: aw" % (indent or "  "))
    return "\n".join(lines) + "\n"


def opencode_hook(args):
    """opencode plugin bridge: JSON on stdin, JSON on stdout; exit 2 with a reason to refuse a todowrite."""
    if args.event == "install":
        return install_opencode(args)
    if args.event == "uninstall":
        return uninstall_hook("opencode", args)
    if args.event == "plugin":
        target = Path(os.path.expanduser(args.dir or "~/.config/opencode/plugins/aw")).resolve()
        target.mkdir(parents=True, exist_ok=True)
        for name, text in OPENCODE_PLUGIN_FILES.items():
            atomic_write(target / name, text)
        print("opencode plugin written to %s (%s)" % (target, ", ".join(sorted(OPENCODE_PLUGIN_FILES))))
        return 0
    if args.event not in OPENCODE_HOOK_EVENTS:
        raise AwError("opencode events: %s, plugin, install" % ", ".join(OPENCODE_HOOK_EVENTS))
    try:
        raw = sys.stdin.read()
        data = json.loads(raw) if raw.strip() else {}
        if data.get("cwd"):
            os.chdir(data["cwd"])
        try:
            ws = Workspace.find()
        except AwError as e:
            if args.event in ("session-start", "status") and "format 1" in str(e):
                print(json.dumps({"line": "\u26a0 aw: this project has an older agents workspace (format 1); aw "
                                          "will not write to it until it is migrated", "context": str(e)}))
            return 0
        who = str(data.get("agent") or os.environ.get("AW_AGENT") or "opencode")
        if args.event == "status":
            print(json.dumps({"line": status_line(ws)}))
        elif args.event == "session-start":
            line, context = session_context(ws, who, "opencode", OPENCODE_LIST_HINT)
            print(json.dumps({"line": line, "context": context}))
        elif args.event == "todo-before":
            refusal = opencode_todo_before(ws, data, who)
            if refusal:
                print(refusal, file=sys.stderr)
                return 2
        elif args.event == "todo-after":
            print(json.dumps({"notes": opencode_todo_after(ws, data, who)}))
    except Exception as e:  # never break the session
        print("aw hook: %s" % e, file=sys.stderr)
        return 0
    return 0


def cmd_hook(args):
    """Entry point for harness hooks. Never breaks the harness: unexpected errors exit 0 silently."""
    if args.harness_name == "opencode":
        return opencode_hook(args)
    if args.harness_name == "omp":
        return omp_hook(args)
    if args.event == "uninstall":
        return uninstall_hook("claude-code", args)
    if args.event not in CLAUDE_HOOK_EVENTS + ("settings", "install"):
        raise AwError("claude-code events: %s, settings, install, uninstall" % ", ".join(CLAUDE_HOOK_EVENTS))
    if args.event in ("settings", "install"):
        script = args.script or str(Path(__file__).resolve())
        base = 'python3 "%s" hook claude-code' % script
        settings = json.loads(json.dumps(CLAUDE_SETTINGS))
        for groups in settings["hooks"].values():
            for g in groups:
                for h in g["hooks"]:
                    h["command"] = h["command"] % base
        if args.event == "settings":
            print(json.dumps(settings, indent=2))
            return 0
        return install_claude_settings(settings, args)
    data = {}
    try:
        raw = sys.stdin.read()
        data = json.loads(raw) if raw.strip() else {}
        if data.get("cwd"):
            os.chdir(data["cwd"])
        try:
            ws = Workspace.find()
        except AwError as e:
            claude_hook_log(args.event, "cwd=%s" % data.get("cwd"), "no workspace" if "format 1" not in str(e)
                            else "format 1 workspace")
            if args.event == "session-start" and "format 1" in str(e):
                print(json.dumps({"systemMessage": "\u26a0 aw: this project has an older agents workspace "
                                                   "(format 1); aw will not write to it until it is migrated",
                                  "hookSpecificOutput": {"hookEventName": "SessionStart",
                                                         "additionalContext": str(e)}}))
            return 0
        # inside a subagent Claude Code sends its name (agent_type); it wins over AW_AGENT, the main agent's name
        who = data.get("agent_type") or os.environ.get("AW_AGENT") or "claude"
        where = "cwd=%s" % data.get("cwd", os.getcwd())
        if args.event == "session-start":
            line, context = claude_session_start(ws, data, who)
            claude_hook_log("session-start", where, "who=" + who, line)
            print(json.dumps({"systemMessage": line,
                              "hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": context}}))
            return 0
        tool = "%s(%s)" % (data.get("tool_name", ""), json.dumps(data.get("tool_input") or {})[:160])
        if args.event == "pre-tool":
            refusal = claude_pre_tool(ws, data, who)
            claude_hook_log("pre-tool", where, tool, "refused: " + refusal if refusal else "ok")
            if refusal:
                print(refusal, file=sys.stderr)
                return 2
            return 0
        if args.event == "post-tool":
            text = claude_post_tool(ws, data, who)
            claude_hook_log("post-tool", where, tool, text or "ok")
            if text:
                print(json.dumps({"hookSpecificOutput": {"hookEventName": "PostToolUse",
                                                         "additionalContext": text}}))
            return 0
        if args.event == "stop":
            text = claude_stop(ws, data, who)
            claude_hook_log("stop", where, text or "ok")
            if text:
                print(json.dumps({"systemMessage": text}))
            return 0
    except Exception as e:  # a hook must never break the session
        import traceback
        claude_hook_log(args.event, "cwd=%s" % data.get("cwd"), "FAILED:", traceback.format_exc())
        print("aw hook: %s" % e, file=sys.stderr)
        return 0
    return 0


# --------------------------------------------------------------------------- two machines


# Conflict copies made by sync tools. (pattern, tool, needs the original to exist)
CONFLICT_COPIES = [
    (re.compile(r"^(?P<base>.+?) \([^()]*conflicted copy[^()]*\)(?P<ext>\.[^./]+)?$", re.I), "Dropbox or Nextcloud", False),
    (re.compile(r"^(?P<base>.+?)\.sync-conflict-\d{8}-\d{6}(?:-[A-Za-z0-9]+)?(?P<ext>\.[^./]+)?$"), "Syncthing", False),
    (re.compile(r"^(?P<base>.+?)\.(?:orig|BACKUP\.\d+|BASE\.\d+|LOCAL\.\d+|REMOTE\.\d+)(?P<ext>\.[^./]+)?$"), "git", True),
    (re.compile(r"^(?P<base>.+?) [2-9](?P<ext>\.[^./]+)$"), "iCloud or the Finder", True),
    (re.compile(r"^(?P<base>.+?) \(\d+\)(?P<ext>\.[^./]+)$"), "a sync tool", True),
]
GIT_MARKER = re.compile(r"^(<{7}|>{7})( |$)")
SYNC_SKIP = ("legacy-v1", ".aw")


def _ws_files(ws):
    """Every file in the workspace except legacy-v1/ and aw's own state in .aw/."""
    out = []
    for dirpath, dirnames, filenames in os.walk(str(ws.ws)):
        rel = Path(dirpath).relative_to(ws.ws)
        if rel.parts[:1] and rel.parts[0] in SYNC_SKIP:
            dirnames[:] = []
            continue
        dirnames[:] = [d for d in dirnames if not (rel == Path(".") and d in SYNC_SKIP)]
        out.extend(Path(dirpath) / f for f in filenames)
    return sorted(out)


def _front_id(path):
    """The id: in a file's frontmatter, read as text (works even when the rest does not parse)."""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    m = re.match(r"^---\n(.*?)\n---", text, re.S)
    if not m:
        return None
    v = re.search(r"(?m)^id:\s*['\"]?([^'\"\n#]+?)['\"]?\s*$", m.group(1))
    return v.group(1).strip().upper() if v else None


def _is_conflict_copy(path, names=None):
    for rx, _, needs_original in CONFLICT_COPIES:
        m = rx.match(path.name)
        if m:
            original = path.with_name(m.group("base") + (m.group("ext") or ""))
            if not needs_original or original.exists():
                return True
    return False


def duplicate_ids(ws):
    """{ID: [paths]} for tasks, docs and decisions whose ID is used by more than one file
    (conflict copies left out: they are reported as copies)."""
    seen = {}
    files = [p for p in ws.task_files() if not _is_conflict_copy(p)]
    for folder in ("docs", "decisions"):
        d = ws.bl / folder
        if d.exists():
            files.extend(sorted(p for p in d.glob("*.md") if p.is_file() and not _is_conflict_copy(p)))
    for p in files:
        tid = _front_id(p)
        if tid:
            seen.setdefault(tid, []).append(p)
    return {k: v for k, v in seen.items() if len(v) > 1}


def sync_problems(ws):
    """Problems left by copying or syncing the workspace between machines: [(kind, text, fix)].
    kind is copy, marker or duplicate. aw refuses writes while any is there (renumber may fix duplicates)."""
    found = []
    files = _ws_files(ws)
    names = {str(p) for p in files}
    for p in files:
        for rx, tool, needs_original in CONFLICT_COPIES:
            m = rx.match(p.name)
            if not m:
                continue
            original = p.with_name(m.group("base") + (m.group("ext") or ""))
            if needs_original and str(original) not in names:
                continue
            found.append(("copy", "conflict copy from %s: %s (original: %s)"
                          % (tool, p.relative_to(ws.ws), original.relative_to(ws.ws)),
                          "compare it with the original, keep what is right in the original, then delete the copy"))
            break
    for p in files:
        if p.suffix not in (".md", ".yml", ".yaml", ".json"):
            continue
        try:
            lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        hits = [i + 1 for i, l in enumerate(lines) if GIT_MARKER.match(l)]
        if hits:
            fix = ("keep the lines from both sides and delete the marker lines (<<<<<<<, =======, >>>>>>>); "
                   "journal lines stay in time order")
            found.append(("marker", "git conflict markers in %s (line %s)"
                          % (p.relative_to(ws.ws), ", ".join(str(h) for h in hits[:4])), fix))
    for tid, paths in sorted(duplicate_ids(ws).items()):
        rels = ", ".join(str(p.relative_to(ws.ws)) for p in paths)
        found.append(("duplicate", "%s is used by %d files: %s" % (tid, len(paths), rels),
                      "give one of them a new ID: aw renumber %s --file \"%s\"" % (tid, paths[-1].relative_to(ws.ws))))
    return found


def require_in_sync(ws, allow=()):
    problems = [p for p in sync_problems(ws) if p[0] not in allow]
    if problems:
        raise AwError("the workspace has %d sync conflict(s) (from copying or syncing it between machines); "
                      "aw will not write until they are fixed. Run `aw check` to see them and how to fix each."
                      % len(problems))


def this_host():
    import socket
    return os.environ.get("AW_HOST") or (socket.gethostname().split(".")[0] or "unknown").lower()


def read_state(path, default=None):
    """aw's own JSON state in .aw/: {} (or default) when missing or unreadable (e.g. after a sync conflict)."""
    path = Path(path)
    if not path.exists():
        return {} if default is None else default
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else ({} if default is None else default)
    except (ValueError, OSError):
        return {} if default is None else default


def state_unreadable(path):
    path = Path(path)
    if not path.exists():
        return False
    try:
        return not isinstance(json.loads(path.read_text(encoding="utf-8")), dict)
    except (ValueError, OSError):
        return True


def note_host(ws):
    """Record which machine wrote the workspace last (.aw/machine.json)."""
    try:
        atomic_write(ws.meta / "machine.json", json.dumps({"host": this_host(), "at": now_iso()}, indent=1))
    except OSError:
        pass


def other_host_note(ws):
    """'last written on <host> at <time> ...' when another machine wrote last, else None."""
    m = read_state(ws.meta / "machine.json")
    host = m.get("host")
    if not host or host == this_host():
        return None
    return ("last written on %s at %s; check this is the latest copy of the workspace"
            % (host, str(m.get("at", "?")).replace("T", " ")[:16] + "Z"))


def repair_state(ws):
    """Rebuild .aw state files that a sync conflict made unreadable. Returns notes. Call under the lock."""
    notes = []
    if state_unreadable(ws.snapshot_path()):
        ws.update_snapshot()
        notes.append(".aw/snapshot.json was unreadable (sync conflict?); rebuilt from the task files as they are now, "
                     "so edits made outside aw before this point are not reported")
    for p in [ws.meta / "rounds.json", ws.meta / "machine.json"] + sorted((ws.meta / "harness").glob("*.json")):
        if state_unreadable(p):
            atomic_write(p, "{}\n")
            notes.append(".aw/%s was unreadable (sync conflict?); reset" % p.relative_to(ws.meta))
    return notes


def sync_report(ws):
    """Text lines for aw check and the session context: problems with fixes, then notes."""
    out = []
    for kind, text, fix in sync_problems(ws):
        out.append("SYNC %s\n      fix: %s" % (text, fix))
    return out


def cmd_renumber(args):
    """Give one of several files that share an ID (made on two machines) a new ID."""
    ws = Workspace.find()
    who, harness = actor(args)
    with ws.lock():
        require_in_sync(ws, allow=("duplicate",))
        old = normalise_id(args.id, ws.prefix())
        paths = duplicate_ids(ws).get(old)
        if not paths:
            raise AwError("%s is not used by more than one file; nothing to renumber" % old)
        want = Path(args.file)
        cands = [p for p in paths if p.resolve() == (want if want.is_absolute() else Path.cwd() / want).resolve()
                 or p.resolve() == (ws.ws / want).resolve() or p.name == want.name]
        if len(cands) != 1:
            raise AwError("--file must name one of: %s" % ", ".join(str(p.relative_to(ws.ws)) for p in paths))
        path = cands[0]
        fm, body = split_doc(path.read_text(encoding="utf-8"))
        kind = "task"
        if path.parent.name in ("docs", "decisions"):
            kind = "doc" if path.parent.name == "docs" else "decision"
            nums = [int(m.group(1)) for p in path.parent.glob("*.md")
                    for m in [re.match(r"^%s-(\d+)$" % kind, _front_id(p) or "", re.I)] if m]
            new = "%s-%d" % (kind, max(nums, default=0) + 1)
            times = {str(fm.get("created_date") or fm.get("date") or "")}
        else:
            parent = fm.get("parent_task_id") if "." in old else None
            new = ws.next_id(parent)
            times = set(re.findall(r"(?m)^created: (\S+)$", get_section(body, "COMMENTS") or ""))
        # journal lines written for this file (same time as its comments) move to the new ID
        moved = 0
        jdir = ws.ws / "journal"
        for jp in sorted(jdir.glob("*.md")) if jdir.exists() else []:
            lines = jp.read_text(encoding="utf-8").split("\n")
            changed = False
            for i, ln in enumerate(lines):
                parts = ln.split(" | ")
                if len(parts) == 5 and parts[3].strip().upper() == old and parts[0].strip() in times:
                    parts[3] = new
                    lines[i] = " | ".join(parts)
                    moved += 1
                    changed = True
            if changed:
                atomic_write(jp, "\n".join(lines))
        fm["id"] = new
        why = "renumbered from %s: the same ID was made on two machines (%d earlier journal line(s) moved)" % (old, moved)
        if kind == "task":
            target = path.with_name("%s - %s.md" % (new.lower(), slugify(str(fm.get("title", "")))))
            line = record(ws, target, fm, body, who, harness, why, old_path=path)
        else:
            target = path.with_name("%s - %s.md" % (new, slugify(str(fm.get("title", "")))))
            atomic_write(target, join_doc(fm, body))
            if target != path:
                os.unlink(str(path))
            line = ws.journal(who, harness, new, why)
        refs = []
        for tid, (p, tfm, _) in ws.load_tasks().items():
            if old in [str(d).upper() for d in tfm.get("dependencies") or []] or \
                    str(tfm.get("parent_task_id") or "").upper() == old:
                refs.append(tid)
        refs = [r for r in refs if r not in (old, new)]
    print("%s -> %s: %s" % (old, new, target.relative_to(ws.ws)))
    print(line, file=sys.stderr)
    if refs:
        print("These tasks point at %s (dependency or parent); check whether they mean %s or %s: %s"
              % (old, old, new, ", ".join(sorted(refs, key=_id_key))))
    return 0


# --------------------------------------------------------------------------- uninstall


def _is_aw_file(path, mark):
    try:
        return Path(path).is_file() and mark in Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False


def _remove_owned_dir(folder, known):
    """Plan removal of aw's files in folder; the folder goes too when nothing else is left in it."""
    folder = Path(folder)
    if not folder.is_dir():
        return []
    ours = [folder / n for n in known if (folder / n).exists()]
    if not any(_is_aw_file(p, "agents-workspace (aw)") for p in ours):
        return []
    others = [p for p in folder.iterdir() if p not in ours]

    def act():
        for p in ours:
            p.unlink()
        if not others:
            folder.rmdir()
    left = "" if not others else " (kept %d other file(s) in it)" % len(others)
    return [("removed %s%s" % (folder, left), act)]


def _backup_then_write(path, text):
    def act():
        backup = path.with_name(path.name + ".bak-" + _dt.datetime.now().strftime("%Y%m%d-%H%M%S"))
        backup.write_bytes(path.read_bytes())
        atomic_write(path, text)
        print("  backup: %s" % backup)
    return act


def _command_files(cdir):
    plan = []
    for name, mark in (("tasks.md", TASKS_COMMAND_MARK), ("hand-off.md", HANDOFF_COMMAND_MARK)):
        p = Path(cdir) / name
        if _is_aw_file(p, mark):
            plan.append(("removed /%s command %s" % (name[:-3], p), lambda p=p: p.unlink()))
    return plan


def plan_uninstall_claude(settings, commands_dir, todo_switch):
    """[(description, action)] to remove aw from Claude Code; kept: [descriptions] left in place."""
    plan, kept = [], []
    settings = Path(settings)
    if settings.exists():
        text = settings.read_text(encoding="utf-8")
        try:
            cfg = json.loads(text) if text.strip() else {}
        except ValueError as e:
            raise AwError("%s is not valid JSON (%s); nothing changed" % (settings, e))
        new = json.loads(json.dumps(cfg))
        removed = []
        hooks = new.get("hooks") or {}
        for event in list(hooks):
            groups = []
            for g in hooks[event] or []:
                hs = [h for h in g.get("hooks") or []
                      if not ("aw.py" in str(h.get("command", "")) and " hook claude-code " in str(h.get("command", "")))]
                if len(hs) != len(g.get("hooks") or []):
                    removed.append(event)
                if hs:
                    groups.append(dict(g, hooks=hs))
            if groups:
                hooks[event] = groups
            else:
                del hooks[event]
        if "hooks" in new and not hooks:
            del new["hooks"]
        env = new.get("env") or {}
        if env.get("CLAUDE_CODE_ENABLE_TODO_TOOLS") == "1":
            if todo_switch:
                del env["CLAUDE_CODE_ENABLE_TODO_TOOLS"]
                removed.append("env CLAUDE_CODE_ENABLE_TODO_TOOLS")
                if not env:
                    del new["env"]
            else:
                kept.append("Claude Code: env CLAUDE_CODE_ENABLE_TODO_TOOLS=1 in %s (the task list)" % settings)
        if new != cfg:
            plan.append(("%s: removed %s" % (settings, ", ".join(dict.fromkeys(
                [r if r.startswith("env") else r + " hook" for r in removed]))),
                _backup_then_write(settings, json.dumps(new, indent=2) + "\n")))
        log = settings.parent / "aw-hooks.log"
        if log.exists():
            plan.append(("removed %s" % log, lambda: log.unlink()))
    plan += _command_files(commands_dir)
    return plan, kept


def _jsonc_remove_todo(text, path):
    """Remove experimental.todo (and an experimental block left empty) by a text edit; check the result."""
    cfg = jsonc_load(text)
    exp = cfg.get("experimental")
    if not isinstance(exp, dict) or "todo" not in exp:
        return text
    m = re.search(r'\n?[ \t]*"experimental"\s*:\s*\{\s*"todo"\s*:\s*true\s*,?\s*\}\s*,?[ \t]*(?=\n|$)', text)
    if m and len(exp) == 1:
        new = text[:m.start()] + text[m.end():]
    else:
        at = _top_level_key(text, "experimental")
        m = re.compile(r'"todo"\s*:\s*true\s*,?[ \t]*').search(text, at or 0)
        if at is None or not m:
            raise AwError("could not find experimental.todo in %s; remove it by hand" % path)
        a, b = m.start(), m.end()
        line_start = text.rfind("\n", 0, a) + 1
        if not text[line_start:a].strip() and text[b:b + 1] in ("\n", ""):
            a, b = line_start, b + 1  # the setting had its own line: remove the line
        new = text[:a] + text[b:]
    want = json.loads(json.dumps(cfg))
    del want["experimental"]["todo"]
    if not want["experimental"] and len(exp) == 1:
        del want["experimental"]
    try:
        if jsonc_load(new) != want:
            raise ValueError
    except ValueError:
        raise AwError("could not remove experimental.todo from %s safely; remove it by hand" % path)
    return new


def plan_uninstall_opencode(config, plugin_dir, todo_switch):
    plan, kept = [], []
    config = Path(config)
    if not config.exists() and config.suffix == ".jsonc" and config.with_suffix(".json").exists():
        config = config.with_suffix(".json")
    plugin_dir = Path(plugin_dir) if plugin_dir else config.parent / "plugins" / "aw"
    plan += _remove_owned_dir(plugin_dir, list(OPENCODE_PLUGIN_FILES) + ["aw-plugin.log"])
    if config.exists():
        text = config.read_text(encoding="utf-8")
        try:
            cfg = jsonc_load(text)
        except ValueError as e:
            raise AwError("%s is not valid JSONC (%s); nothing changed" % (config, e))
        new, what = text, []
        for e in [e for e in (cfg.get("plugins") or []) if isinstance(e, str)
                  and e.rstrip("/").endswith(OPENCODE_PLUGIN_MARK)]:
            m = re.search(r'\n[ \t]*%s,?[ \t]*(?=\n)' % re.escape(json.dumps(e)), new)
            if not m:
                raise AwError("could not remove the plugin entry %s from %s; nothing changed" % (e, config))
            new = new[:m.start()] + new[m.end():]
            what.append("plugin entry %s" % e)
        if (cfg.get("experimental") or {}).get("todo") is True:
            if todo_switch:
                new = _jsonc_remove_todo(new, config)
                what.append("experimental.todo")
            else:
                kept.append("opencode: experimental.todo = true in %s (the todo list)" % config)
        if new != text:
            plan.append(("%s: removed %s" % (config, ", ".join(what)), _backup_then_write(config, new)))
    plan += _command_files(config.parent / "commands")
    return plan, kept


def _yaml_remove_todo_backend(text):
    """Remove todo.backend: aw (flat or nested); drop a `todo:` block left empty."""
    lines = text.splitlines()
    out, i = [], 0
    while i < len(lines):
        l = lines[i]
        if re.match(r"^todo\.backend\s*:\s*['\"]?aw['\"]?\s*(#.*)?$", l):
            i += 1
            continue
        if re.match(r"^todo\s*:\s*(#.*)?$", l):
            j = i + 1
            block = []
            while j < len(lines) and (not lines[j].strip() or lines[j].startswith((" ", "\t"))):
                block.append(lines[j])
                j += 1
            rest = [b for b in block if not re.match(r"^\s+backend\s*:\s*['\"]?aw['\"]?\s*(#.*)?$", b)]
            if any(b.strip() and not b.strip().startswith("#") for b in rest):
                out.append(l)
                out.extend(rest)
            else:
                out.extend(b for b in rest if not b.strip())
            i = j
            continue
        out.append(l)
        i += 1
    return "\n".join(out) + ("\n" if out else "")


def plan_uninstall_omp(agent_dir):
    agent_dir = Path(agent_dir)
    plan = _remove_owned_dir(agent_dir / "extensions" / "aw", ["index.ts", "aw-shared.ts", "aw-plugin.log"])
    link = agent_dir / "skills" / "agents-workspace"
    if link.is_symlink() and _is_aw_skill(link):
        plan.append(("removed skill link %s" % link, lambda: link.unlink()))
    cfg = agent_dir / "config.yml"
    if not cfg.exists() and (agent_dir / "config.yaml").exists():
        cfg = agent_dir / "config.yaml"
    if cfg.exists():
        text = cfg.read_text(encoding="utf-8")
        new = _yaml_remove_todo_backend(text)
        if new != text:
            plan.append(("%s: removed todo.backend: aw (omp goes back to its own todo list)" % cfg,
                         _backup_then_write(cfg, new)))
    return plan, []


def run_plan(plan, kept, dry_run, nothing, switches_hint):
    if not plan:
        print(nothing)
    elif dry_run:
        print("would do:")
        for d, _ in plan:
            print("  " + d)
    else:
        for d, act in plan:
            act()
            print("  " + d)
    if kept:
        print("\nKept the task-list settings, which work without aw:")
        for k in kept:
            print("  " + k)
        print("To remove them too: " + switches_hint)
    return 0


def uninstall_hook(harness, args):
    hint = "aw hook %s uninstall --todo-switch" % harness
    if harness == "claude-code":
        plan, kept = plan_uninstall_claude(os.path.expanduser(args.settings or "~/.claude/settings.json"),
                                           os.path.expanduser(args.commands_dir or "~/.claude/commands"),
                                           args.todo_switch)
    elif harness == "opencode":
        plan, kept = plan_uninstall_opencode(os.path.expanduser(args.config or "~/.config/opencode/opencode.jsonc"),
                                             os.path.expanduser(args.dir) if args.dir else None, args.todo_switch)
    else:
        plan, kept = plan_uninstall_omp(os.path.expanduser(args.agent_dir or "~/.omp/agent"))
    return run_plan(plan, kept, args.dry_run, "aw is not installed in %s; nothing to remove" % harness, hint)


def cmd_uninstall(args):
    """Remove everything `aw install` and the hook installers wrote. Project workspaces are not touched."""
    home = Path(os.path.expanduser(args.home or "~"))
    plan, kept = [], []
    claude = home / ".claude"
    if claude.is_dir():
        p, k = plan_uninstall_claude(claude / "settings.json", claude / "commands", args.claude_code)
        plan += p
        kept += k
        link = claude / "skills" / "agents-workspace"
        if link.is_symlink():
            plan.append(("removed Claude Code link %s" % link, lambda: link.unlink()))
        elif link.is_dir() and _is_aw_skill(link):
            plan.append(("removed the old skill copy %s" % link, lambda: shutil.rmtree(str(link))))
    oc = home / ".config" / "opencode"
    if oc.is_dir():
        p, k = plan_uninstall_opencode(oc / "opencode.jsonc", None, args.opencode)
        plan += p
        kept += k
    if (home / ".omp" / "agent").is_dir():
        plan += plan_uninstall_omp(home / ".omp" / "agent")[0]
    # the aw command: --path, else any aw script on PATH that aw wrote
    dirs = [os.path.expanduser(args.path)] if args.path else os.environ.get("PATH", "").split(os.pathsep)
    for d in dict.fromkeys(x for x in dirs if x):
        cmd = Path(d) / "aw"
        if cmd.is_symlink() and os.path.realpath(cmd).endswith("aw.py"):
            plan.append(("removed the aw command link %s" % cmd, lambda cmd=cmd: cmd.unlink()))
        elif _is_aw_file(cmd, AW_COMMAND_MARK):
            plan.append(("removed the aw command %s" % cmd, lambda cmd=cmd: cmd.unlink()))
    skill = home / ".agents" / "skills" / "agents-workspace"
    if skill.is_dir() and not skill.is_symlink() and _is_aw_skill(skill):
        plan.append(("removed aw %s from %s" % (installed_version(skill / "scripts" / "aw.py") or "?", skill),
                     lambda: shutil.rmtree(str(skill))))
    flags = " ".join(f for f, k in (("--claude-code", "Claude Code"), ("--opencode", "opencode"))
                     if any(x.startswith(k) for x in kept))
    run_plan(plan, kept, args.dry_run, "aw is not installed for this user; nothing to remove",
             "aw uninstall %s" % flags)
    if claude.is_dir() and claude_plugin_enabled(claude / "settings.json"):
        print("\nThe aw Claude Code plugin is still enabled; remove it in Claude Code with /plugin uninstall aw@aw")
    if plan and not args.dry_run:
        print("\nProject workspaces (.agents-workspace/) were not touched. Hermes: remove ~/.agents/skills from "
              "skills.external_dirs in ~/.hermes/config.yaml if nothing else uses it.")
    return 0


# --------------------------------------------------------------------------- Claude Code hook log


def claude_hook_log(*parts):
    """One line in aw-hooks.log next to Claude Code's settings (AW_HOOK_LOG overrides). Kept under 200 kB
    by dropping the older half. Never raises."""
    try:
        path = Path(os.environ.get("AW_HOOK_LOG") or
                    Path(os.path.expanduser(os.environ.get("CLAUDE_CONFIG_DIR") or "~/.claude")) / "aw-hooks.log")
        if not path.parent.is_dir():
            return
        if path.exists() and path.stat().st_size > 200000:
            data = path.read_text(encoding="utf-8", errors="replace")
            path.write_text(data[len(data) // 2:].split("\n", 1)[-1], encoding="utf-8")
        text = " ".join(p if isinstance(p, str) else json.dumps(p) for p in parts)
        with open(str(path), "a", encoding="utf-8") as fh:
            fh.write("%s %s\n" % (now_iso(), re.sub(r"\s*\n\s*", " / ", text)))
    except Exception:
        pass


# --------------------------------------------------------------------------- cli


def build_parser():
    p = argparse.ArgumentParser(prog="aw", description=__doc__.split("\n\n")[0])
    p.add_argument("--version", action="version",
                   version="aw %s (workspace format %d, Backlog.md format %s)" % (AW_VERSION, AW_FORMAT,
                                                                                BACKLOG_FORMAT_VERSION))
    sub = p.add_subparsers(dest="cmd")

    def who(sp):
        sp.add_argument("--by", help="agent id or 'user' (or env AW_AGENT)")
        sp.add_argument("--harness", help="claude-code, opencode, omp (oh-my-pi), hermes, user, ... (or env AW_HARNESS)")

    sub.add_parser("backlog", help="run Backlog.md from .agents-workspace/ (all arguments passed through)")
    s = sub.add_parser("hook", help="harness hook handler (reads the hook's JSON on stdin)")
    s.add_argument("harness_name", choices=["claude-code", "opencode", "omp"])
    s.add_argument("event", help="claude-code: %s, settings, install, uninstall; opencode: %s, plugin, install, uninstall; omp: %s, install, uninstall"
                   % (", ".join(CLAUDE_HOOK_EVENTS), ", ".join(OPENCODE_HOOK_EVENTS), ", ".join(OMP_HOOK_EVENTS)))
    s.add_argument("--dir", help="opencode plugin: folder to write the plugin into")
    s.add_argument("--config", help="opencode install: config file (default ~/.config/opencode/opencode.jsonc)")
    s.add_argument("--plugin-ref", help="opencode install: also add this entry to \"plugins\" (default: none; opencode finds <config>/plugins/aw itself)")
    s.add_argument("--script", help="path of aw.py used in the hook commands")
    s.add_argument("--settings", help="settings.json to merge into (default ~/.claude/settings.json)")
    s.add_argument("--dry-run", action="store_true", help="with install: show what would be added")
    s.add_argument("--commands-dir", help="claude-code install: folder for the /tasks command (default ~/.claude/commands)")
    s.add_argument("--agent-dir", help="omp install: omp agent folder (default ~/.omp/agent)")
    s.add_argument("--todo-switch", action="store_true",
                   help="uninstall: also remove the task-list setting (Claude Code env, opencode experimental.todo)")
    s = sub.add_parser("handoff", help="list what this session touched and print the hand-off steps (read-only)")
    s.add_argument("--by", help="the agent handing off (default: the newest round in --harness)")
    s.add_argument("--harness", help="claude-code, opencode, omp, ...")
    s = sub.add_parser("install", help="install aw for this user (~/.agents/skills, a Claude Code link); "
                                       "'install command --path DIR' adds the aw command")
    s.add_argument("what", nargs="?", choices=["command"], help="command: write an `aw` script into --path")
    s.add_argument("--path", help="install command: folder for the aw script (pick one on your PATH)")
    s.add_argument("--home", help=argparse.SUPPRESS)
    s.add_argument("--dry-run", action="store_true", help="show what would be done")
    s = sub.add_parser("uninstall", help="remove what aw install and the hook installers wrote "
                                         "(project workspaces are not touched)")
    s.add_argument("--claude-code", action="store_true", help="also remove CLAUDE_CODE_ENABLE_TODO_TOOLS")
    s.add_argument("--opencode", action="store_true", help="also remove experimental.todo")
    s.add_argument("--path", help="folder of the aw command (default: look on PATH)")
    s.add_argument("--home", help=argparse.SUPPRESS)
    s.add_argument("--dry-run", action="store_true", help="show what would be removed")
    s = sub.add_parser("renumber", help="give one of two files that share an ID (made on two machines) a new ID")
    s.add_argument("id")
    s.add_argument("--file", required=True, help="the file to renumber (as aw check lists it)")
    who(s)
    s = sub.add_parser("skill", help="print the agents-workspace skill, or install it")
    s.add_argument("--install", metavar="SKILLS_DIR",
                   help="harness skills folder; writes SKILLS_DIR/agents-workspace/{SKILL.md,scripts/aw.py}")
    s.add_argument("--force", action="store_true", help="replace an existing installation")

    s = sub.add_parser("init", help="create the workspace in this project")
    s.add_argument("--root")
    s.add_argument("--name")
    s.add_argument("--statuses", help="comma-separated, final status last (default: %s)" % ", ".join(DEFAULT_STATUSES))
    who(s)

    s = sub.add_parser("new", help="create a task")
    s.add_argument("title")
    s.add_argument("-a", "--assignee")
    s.add_argument("-s", "--status")
    s.add_argument("-l", "--labels")
    s.add_argument("-d", "--description")
    s.add_argument("--description-file", metavar="FILE", help="take the description from this file (instead of -d)")
    s.add_argument("--ac", action="append", help="acceptance criterion (repeatable)")
    s.add_argument("--notes")
    s.add_argument("--priority", choices=["high", "medium", "low", "High", "Medium", "Low"])
    s.add_argument("-p", "--parent")
    s.add_argument("--dep", help="comma-separated task ids")
    s.add_argument("--ref", action="append")
    who(s)

    s = sub.add_parser("set", help="change a task")
    s.add_argument("task")
    s.add_argument("-s", "--status")
    s.add_argument("-t", "--title")
    s.add_argument("-a", "--assignee")
    s.add_argument("--priority", choices=["high", "medium", "low", "High", "Medium", "Low"])
    s.add_argument("--add-label")
    s.add_argument("--remove-label")
    s.add_argument("--dep")
    s.add_argument("--add-ac", action="append")
    s.add_argument("--check-ac", type=int, action="append", help="tick acceptance criterion N (repeatable)")
    s.add_argument("--uncheck-ac", type=int, action="append")
    s.add_argument("-d", "--description")
    s.add_argument("--description-file", metavar="FILE", help="take the description from this file (instead of -d)")
    s.add_argument("--plan")
    s.add_argument("--append-notes")
    s.add_argument("--summary")
    s.add_argument("-m", "--message", help="why, added to the comment and journal line")
    who(s)

    s = sub.add_parser("obsolete", help="drop a task: record why, move it to the archive")
    s.add_argument("task")
    s.add_argument("--reason", required=True)
    who(s)

    s = sub.add_parser("comment", help="add a comment to a task")
    s.add_argument("task")
    s.add_argument("text", nargs="?", help="the comment (or --file)")
    s.add_argument("--file", help="take the comment from this file (long or Markdown text: no shell quoting)")
    who(s)

    s = sub.add_parser("show", help="print a task file")
    s.add_argument("task")

    s = sub.add_parser("list", help="list tasks")
    s.add_argument("--open", action="store_true")
    s.add_argument("--status")
    s.add_argument("--owner")
    s.add_argument("--label", help="only tasks with this label")
    s.add_argument("--parent", help="only the subtasks of this task")
    s.add_argument("--json", action="store_true")

    s = sub.add_parser("archive", help="move Done tasks to the archive (off the board), a family (parent and subtasks) "
                                       "at a time, with a journal line each")
    s.add_argument("--older-than", type=int, default=30, metavar="DAYS",
                   help="only tasks Done and last changed more than DAYS ago (default 30)")
    s.add_argument("--all", action="store_true", help="every Done task, whatever its age")
    s.add_argument("--dry-run", action="store_true", help="list what would move; change nothing")
    who(s)

    s = sub.add_parser("board", help="print a Markdown board (inbox first; Done counted, not listed)")
    s.add_argument("view", nargs="?", choices=["browser", "stop"],
                   help="browser: open Backlog.md's web board (background, localhost); stop: stop it")
    s.add_argument("--done", action="store_true", help="also list Done tasks")

    s = sub.add_parser("journal", help="print journal lines")
    s.add_argument("--task")
    s.add_argument("--tail", type=int)

    s = sub.add_parser("check", help="validate files and report direct edits")
    s.add_argument("--record", action="store_true", help="write journal lines for direct edits")
    who(s)

    s = sub.add_parser("round", help="record direct edits, then show changes since your last round")
    who(s)

    s = sub.add_parser("migrate", help="convert a format 1 workspace (dry run into a preview folder)")
    s.add_argument("project", nargs="?", help="project root holding the old .agents-workspace (default: here)")
    s.add_argument("--preview", help="dry run: empty folder outside the project for the result and report")
    s.add_argument("--apply", action="store_true",
                   help="convert in place; originals are removed only after their legacy-v1 copies match")

    s = sub.add_parser("doc", help="create a doc, or update one: aw doc doc-3 --file draft.md -m why")
    s.add_argument("title", help="the new doc's title, or the id of a doc to update (doc-3)")
    s.add_argument("--text")
    s.add_argument("--file", help="take the text from this file (instead of --text)")
    s.add_argument("--title", dest="title_new", help="update: rename the doc")
    s.add_argument("-m", "--message", help="update: why (goes into the journal)")
    who(s)

    s = sub.add_parser("decision", help="create a decision, or update one: aw decision decision-2 --status accepted")
    s.add_argument("title", help="the new decision's title, or the id of one to update (decision-2)")
    s.add_argument("--status", choices=["proposed", "accepted", "rejected", "superseded"])
    s.add_argument("--context")
    s.add_argument("--text", help="the decision")
    s.add_argument("--consequences")
    s.add_argument("--file", help="the whole decision text from this file (instead of the sections)")
    s.add_argument("--title", dest="title_new", help="update: rename the decision")
    s.add_argument("-m", "--message", help="update: why (goes into the journal)")
    who(s)
    return p


WRITE_COMMANDS = {"new", "set", "comment", "obsolete", "archive", "doc", "decision", "round", "renumber"}


def cmd_backlog(rest):
    """Run Backlog.md inside .agents-workspace/, passing every argument through."""
    ws = Workspace.find()
    exe = shutil.which("backlog")
    if not exe:
        raise AwError("Backlog.md is not installed (`npm i -g backlog.md`). aw works without it.")
    state, fmt = detect_format(ws.root)
    if state != "current":
        print("aw: warning: " + format_problem(state, fmt, ws.ws), file=sys.stderr)
    return subprocess.call([exe] + list(rest), cwd=str(ws.ws))


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["backlog"]:
        try:
            return cmd_backlog(argv[1:])
        except AwError as e:
            print("aw: %s" % e, file=sys.stderr)
            return 2
    p = build_parser()
    args = p.parse_args(argv)
    if not args.cmd:
        p.print_help()
        return 2
    handlers = {
        "skill": cmd_skill, "install": cmd_install, "init": cmd_init, "handoff": cmd_handoff, "new": cmd_new, "set": cmd_set, "comment": cmd_comment, "obsolete": cmd_obsolete, "archive": cmd_archive,
        "show": cmd_show, "list": cmd_list, "board": cmd_board, "journal": cmd_journal,
        "check": cmd_check, "round": cmd_round, "renumber": cmd_renumber, "uninstall": cmd_uninstall, "migrate": cmd_migrate, "hook": cmd_hook,
        "doc": lambda a: cmd_doc(a, "doc"), "decision": lambda a: cmd_doc(a, "decision"),
    }
    try:
        _texts_from_files(args)
        if args.cmd in WRITE_COMMANDS:
            ws = Workspace.find()
            ws.require_writable()
            if args.cmd != "renumber":
                require_in_sync(ws)
        return handlers[args.cmd](args)
    except AwError as e:
        print("aw: %s" % e, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
