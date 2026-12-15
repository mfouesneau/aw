"""Tests for aw. Run: python3 -m unittest discover -s tests (from the aw folder).

Backlog.md compatibility tests run only when the `backlog` command is installed.
"""

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
AW = HERE.parent / "skills" / "agents-workspace" / "scripts" / "aw.py"
sys.path.insert(0, str(AW.parent))
import aw  # noqa: E402

# Claude Code hooks run by the tests must not write to the real ~/.claude/aw-hooks.log
os.environ["AW_HOOK_LOG"] = str(Path(tempfile.gettempdir()) / "aw-test-hooks.log")


def run(cwd, *args, env=None, check=True):
    e = dict(os.environ, AW_HARNESS="test")
    e.pop("AW_AGENT", None)
    if env:
        e.update(env)
    r = subprocess.run([sys.executable, str(AW)] + list(args), cwd=cwd, env=e,
                       capture_output=True, text=True)
    if check and r.returncode != 0:
        raise AssertionError("aw %s failed (%d):\n%s\n%s" % (" ".join(args), r.returncode, r.stdout, r.stderr))
    return r


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="aw-test-"))
        run(self.dir, "init", "--by", "grace")
        self.ws = aw.Workspace(self.dir)

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def journal(self):
        return self.ws.journal_lines()


class TestRecording(Base):
    def test_new_writes_task_comment_and_journal(self):
        r = run(self.dir, "new", "Fit the curve", "-a", "jarvis", "--ac", "converges", "--by", "grace")
        self.assertEqual(r.stdout.strip(), "TASK-1")
        path, fm, body = self.ws.get_task("1")
        self.assertEqual(path.name, "task-1 - Fit-the-curve.md")
        self.assertEqual(fm["assignee"], ["@jarvis"])
        self.assertIn("author: @grace", body)
        self.assertEqual(aw.ac_items(body), [[False, "converges"]])
        last = self.journal()[-1].split(" | ")
        self.assertEqual(last[1:4], ["grace", "test", "TASK-1"])

    def test_every_set_leaves_comment_and_journal_line(self):
        run(self.dir, "new", "A", "--by", "grace")
        before = len(self.journal())
        run(self.dir, "set", "1", "-s", "In Progress", "-m", "go", "--by", "jarvis")
        _, fm, body = self.ws.get_task("1")
        self.assertEqual(fm["status"], "In Progress")
        self.assertEqual(body.count("author: @jarvis"), 1)
        self.assertEqual(len(self.journal()), before + 1)
        self.assertIn("status: To Do -> In Progress. go", self.journal()[-1])

    def test_who_is_required(self):
        r = run(self.dir, "new", "A", check=False)
        self.assertEqual(r.returncode, 2)
        self.assertIn("--by", r.stderr)
        r = run(self.dir, "new", "A", env={"AW_AGENT": "maestro"})
        self.assertIn("| maestro |", self.journal()[-1])

    def test_user_edit_through_harness_is_recorded_as_user(self):
        run(self.dir, "new", "A", "--by", "grace")
        run(self.dir, "set", "1", "-s", "Done", "--by", "user", "--harness", "claude-code")
        self.assertIn("| user | claude-code | TASK-1 |", self.journal()[-1])

    def test_bad_status_and_missing_dependency_refused(self):
        run(self.dir, "new", "A", "--by", "grace")
        self.assertEqual(run(self.dir, "set", "1", "-s", "Nope", "--by", "x", check=False).returncode, 2)
        self.assertEqual(run(self.dir, "new", "B", "--dep", "9", "--by", "x", check=False).returncode, 2)

    def test_subtask_ids_and_rename(self):
        run(self.dir, "new", "Parent", "--by", "g")
        self.assertEqual(run(self.dir, "new", "Child", "-p", "1", "--by", "g").stdout.strip(), "TASK-1.1")
        self.assertEqual(run(self.dir, "new", "Child 2", "-p", "TASK-1", "--by", "g").stdout.strip(), "TASK-1.2")
        run(self.dir, "set", "1.1", "-t", "Renamed child", "--by", "g")
        names = sorted(p.name for p in self.ws.task_files())
        self.assertIn("task-1.1 - Renamed-child.md", names)
        self.assertNotIn("task-1.1 - Child.md", names)
        self.assertEqual(run(self.dir, "check").stdout.strip(), "ok")

    def test_comment_with_separator_line_refused(self):
        run(self.dir, "new", "A", "--by", "g")
        self.assertEqual(run(self.dir, "comment", "1", "a\n---\nb", "--by", "g", check=False).returncode, 2)

    def test_parallel_writers_get_unique_ids(self):
        def make(i):
            return run(self.dir, "new", "T%d" % i, "--by", "agent%d" % i).stdout.strip()
        with ThreadPoolExecutor(8) as ex:
            ids = list(ex.map(make, range(16)))
        self.assertEqual(len(set(ids)), 16)
        self.assertEqual(run(self.dir, "check").stdout.strip(), "ok")
        self.assertEqual(sum(1 for l in self.journal() if "created: T" in l), 16)


class TestCheckAndRounds(Base):
    def test_direct_edit_detected_and_recorded_once(self):
        run(self.dir, "new", "A", "--by", "g")
        path, fm, body = self.ws.get_task("1")
        path.write_text(path.read_text().replace("status: To Do", "status: Done"))
        out = run(self.dir, "check").stdout
        self.assertIn("DIRECT EDIT TASK-1: edited outside aw: status: To Do -> Done", out)
        run(self.dir, "check", "--record", "--by", "grace")
        self.assertIn("| external | - | TASK-1 |", self.journal()[-1])
        self.assertEqual(run(self.dir, "check").stdout.strip(), "ok")

    def test_round_shows_only_new_lines(self):
        run(self.dir, "new", "A", "--by", "g")
        first = run(self.dir, "round", "--by", "grace").stdout
        self.assertIn("TASK-1", first)
        second = run(self.dir, "round", "--by", "grace").stdout
        self.assertIn("none", second)
        run(self.dir, "set", "1", "-s", "Done", "--by", "user")
        third = run(self.dir, "round", "--by", "grace").stdout
        self.assertIn("| user |", third)
        self.assertNotIn("created: A", third)

    def test_validation_problems(self):
        run(self.dir, "new", "A", "--by", "g")
        run(self.dir, "new", "B", "--dep", "1", "--by", "g")
        p1, _, _ = self.ws.get_task("1")
        p1.write_text(p1.read_text().replace("dependencies: []", "dependencies:\n  - TASK-2"))
        p2, _, _ = self.ws.get_task("2")
        p2.write_text(p2.read_text().replace("status: To Do", "status: Weird"))
        r = run(self.dir, "check", check=False)
        self.assertEqual(r.returncode, 1)
        self.assertIn("dependency cycle", r.stdout)
        self.assertIn("status 'Weird' not in config", r.stdout)

    def test_unpaired_markers_reported(self):
        run(self.dir, "new", "A", "-d", "desc", "--by", "g")
        p, _, _ = self.ws.get_task("1")
        p.write_text(p.read_text().replace("<!-- SECTION:DESCRIPTION:END -->", ""))
        r = run(self.dir, "check", check=False)
        self.assertIn("unpaired markers", r.stdout)


class TestFormat(unittest.TestCase):
    def test_slugs_match_backlog_probes(self):
        # Filenames observed from Backlog.md 1.57.4 for these titles.
        probes = {
            "Fix: a/b test (v2) & more's 'quote' émigré": "Fix-a-b-test-v2-mores-quote-émigré",
            "a_b c": "a_b-c", "x--y": "x-y", "  lead trail  ": "lead-trail", "dots.v1.2": "dots.v1.2",
            "tab\tx": "tab-x", "comma, semi; colon:": "comma-semi-colon", "UPPER lower": "UPPER-lower",
            "100% #tag @at": "100-tag-at", "a/b\\c": "a-b-c", "émigré ñ 中文": "émigré-ñ-中文",
            "plus+eq=": "pluseq", "[br] {cb} <ang>": "br-cb-ang", "x - y": "x-y",
        }
        for title, slug in probes.items():
            self.assertEqual(aw.slugify(title), slug, title)

    def test_frontmatter_round_trip(self):
        fm = {"id": "TASK-3", "title": "Fix: it's 'quoted'", "status": "In Progress",
              "assignee": ["@jarvis"], "created_date": "2026-12-13T11:38:00Z", "labels": [],
              "dependencies": ["TASK-1"], "ordinal": 4000}
        text = aw.join_doc(fm, "\n")
        back, _ = aw.split_doc(text)
        self.assertEqual(back, fm)
        self.assertIn("title: 'Fix: it''s ''quoted'''", text)
        self.assertIn("  - '@jarvis'", text)

    def test_builtin_parser_without_pyyaml(self):
        saved = aw._yaml
        aw._yaml = None
        try:
            text = ("id: TASK-1\ntitle: 'A: b'\nstatus: To Do\nassignee:\n  - '@x'\n"
                    "labels: []\nordinal: 1000\nstatuses: [\"To Do\", \"Done\"]\n")
            d = aw.parse_yaml_subset(text)
            self.assertEqual(d["title"], "A: b")
            self.assertEqual(d["assignee"], ["@x"])
            self.assertEqual(d["ordinal"], 1000)
            self.assertEqual(d["statuses"], ["To Do", "Done"])
        finally:
            aw._yaml = saved


class TestStatusesAndObsolete(Base):
    def test_default_statuses(self):
        self.assertEqual(self.ws.statuses(),
                         ["Unknown", "To Do", "In Progress", "Blocked", "Help Needed", "Done"])
        run(self.dir, "new", "A", "--by", "g")
        self.assertEqual(self.ws.get_task("1")[1]["status"], "To Do")
        run(self.dir, "new", "B", "-s", "Unknown", "--by", "g")
        run(self.dir, "set", "1", "-s", "Help Needed", "--by", "jarvis")
        self.assertEqual(run(self.dir, "check").stdout.strip(), "ok")

    def test_obsolete_moves_to_archive_with_reason(self):
        run(self.dir, "new", "A", "--by", "g")
        run(self.dir, "new", "B", "--dep", "1", "--by", "g")
        r = run(self.dir, "obsolete", "1", "--reason", "superseded by B", "--by", "user")
        self.assertIn("WARNING TASK-2 depends on TASK-1", r.stdout)
        path, fm, body = self.ws.get_task("1")
        self.assertIn("archive", path.parts)
        self.assertIn("obsolete", fm["labels"])
        self.assertIn("Obsolete: superseded by B", aw.get_section(body, "FINAL_SUMMARY"))
        self.assertIn("obsoleted (was To Do), moved to archive: superseded by B", self.journal()[-1])
        listed = run(self.dir, "list", "--open").stdout
        self.assertNotIn("TASK-1 ", listed)
        self.assertEqual(run(self.dir, "check").stdout.strip(), "ok")

    def test_obsolete_needs_reason_and_is_not_a_status(self):
        run(self.dir, "new", "A", "--by", "g")
        self.assertEqual(run(self.dir, "obsolete", "1", "--reason", " ", "--by", "g", check=False).returncode, 2)
        r = run(self.dir, "set", "1", "-s", "Obsolete", "--by", "g", check=False)
        self.assertIn("aw obsolete", r.stderr)


class TestBoard(Base):
    def test_inbox_first_and_done_counted(self):
        run(self.dir, "new", "A", "--by", "grace")
        run(self.dir, "new", "B", "-s", "Help Needed", "--by", "grace")
        run(self.dir, "new", "C", "-s", "Done", "--by", "grace")
        out = run(self.dir, "board").stdout
        heads = [l for l in out.splitlines() if l.startswith("## ")]
        self.assertEqual(heads, ["## Waiting on you (1)", "## To Do (1)", "## Help Needed (1)",
                                 "## Done (1, hidden; aw board --done to list)"])
        self.assertIn("aw: 2 open \u00b7 0 in progress \u00b7 1 waiting on you", out)
        self.assertNotIn("TASK-3 C", out)
        self.assertIn("TASK-3 C", run(self.dir, "board", "--done").stdout)


class TestBoardBrowser(Base):
    def test_browser_starts_reopens_and_stops(self):
        import socket
        with socket.socket() as sk:
            sk.bind(("127.0.0.1", 0))
            port = sk.getsockname()[1]
        cfg = self.dir / ".agents-workspace" / "backlog" / "config.yml"
        cfg.write_text(cfg.read_text().replace("default_port: 6420", "default_port: %d" % port))
        fake = self.dir / "bin"
        fake.mkdir()
        (fake / "backlog").write_text('#!/bin/sh\n# args: browser --port P --host H --no-open\n'
                                      'exec %s -m http.server "$3" --bind "$5"\n' % sys.executable)
        (fake / "backlog").chmod(0o755)
        env = {"PATH": "%s:%s" % (fake, os.environ["PATH"]), "BROWSER": "true"}
        try:
            r = run(self.dir, "board", "browser", env=env)
            self.assertIn("board running at http://127.0.0.1:%d" % port, r.stdout)
            self.assertIn("already running", run(self.dir, "board", "browser", env=env).stdout)
        finally:
            self.assertIn("board stopped", run(self.dir, "board", "stop", env=env).stdout)
        self.assertIn("no board started", run(self.dir, "board", "stop", env=env).stdout)

    def test_browser_without_backlog_is_explained(self):
        import socket
        with socket.socket() as sk:  # a free port: a real board may be running on the default one
            sk.bind(("127.0.0.1", 0))
            port = sk.getsockname()[1]
        cfg = self.dir / ".agents-workspace" / "backlog" / "config.yml"
        cfg.write_text(cfg.read_text().replace("default_port: 6420", "default_port: %d" % port))
        r = run(self.dir, "board", "browser", env={"PATH": "/nonexistent"}, check=False)
        self.assertIn("not installed", r.stderr)


class TestUserInbox(Base):
    def test_help_needed_puts_user_first_and_moving_on_removes_it(self):
        run(self.dir, "new", "A", "-a", "jarvis", "--by", "grace")
        run(self.dir, "set", "1", "-s", "Help Needed", "--by", "jarvis")
        _, fm, _ = self.ws.get_task("1")
        self.assertEqual(fm["assignee"], ["@user", "@jarvis"])
        self.assertIn("needs-user", fm["labels"])
        self.assertIn("assigned to user (status Help Needed)", self.journal()[-1])
        self.assertIn("TASK-1", run(self.dir, "list", "--owner", "user").stdout)
        run(self.dir, "set", "1", "-s", "In Progress", "--by", "user")
        _, fm, _ = self.ws.get_task("1")
        self.assertEqual(fm["assignee"], ["@jarvis"])
        self.assertNotIn("needs-user", fm.get("labels") or [])
        self.assertIn("user unassigned (status In Progress)", self.journal()[-1])

    def test_unknown_also_routes_and_blocked_does_not(self):
        run(self.dir, "new", "A", "-s", "Unknown", "--by", "grace")
        run(self.dir, "new", "B", "-a", "jarvis", "-s", "Blocked", "--by", "grace")
        self.assertEqual(self.ws.get_task("1")[1]["assignee"], ["@user"])
        self.assertEqual(self.ws.get_task("2")[1]["assignee"], ["@jarvis"])

    def test_user_assigned_by_hand_stays_assigned(self):
        run(self.dir, "new", "A", "-a", "user,jarvis", "--by", "user")
        run(self.dir, "set", "1", "-s", "Help Needed", "--by", "jarvis")
        run(self.dir, "set", "1", "-s", "Done", "--by", "user")
        _, fm, _ = self.ws.get_task("1")
        self.assertEqual(fm["assignee"], ["@user", "@jarvis"])

    def test_explicit_assignee_wins(self):
        run(self.dir, "new", "A", "-a", "jarvis", "--by", "grace")
        run(self.dir, "set", "1", "-s", "Help Needed", "-a", "maestro", "--by", "grace")
        self.assertEqual(self.ws.get_task("1")[1]["assignee"], ["@maestro"])


class TestFormatDetection(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="aw-fmt-"))

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_format1_is_refused_with_clear_message(self):
        old = self.dir / ".agents-workspace"
        old.mkdir()
        (old / "task-plan.md").write_text("# plan\n")
        for args in (["list"], ["new", "A", "--by", "grace"], ["init", "--by", "grace"]):
            r = run(self.dir, *args, check=False)
            self.assertEqual(r.returncode, 2, args)
            self.assertIn("older agents workspace (format 1", r.stderr)
            self.assertIn("aw migrate", r.stderr)
        self.assertEqual(sorted(p.name for p in old.iterdir()), ["task-plan.md"])

    def test_init_writes_readable_format(self):
        run(self.dir, "init", "--by", "grace")
        self.assertEqual(aw.read_format(self.dir / ".agents-workspace"), aw.AW_FORMAT)
        self.assertEqual(aw.detect_format(self.dir), ("current", aw.AW_FORMAT))
        self.assertEqual(run(self.dir, "check").stdout.strip(), "ok")

    def mark(self, header):
        run(self.dir, "init", "--by", "grace")
        run(self.dir, "new", "A", "--by", "grace")
        wsmd = self.dir / ".agents-workspace" / "WORKSPACE.md"
        body = wsmd.read_text().split("---\n", 2)[2]
        wsmd.write_text(header + body)

    def test_newer_format_reads_but_refuses_writes(self):
        self.mark("---\naw_format: %d\n---\n" % (aw.AW_FORMAT + 1))
        self.assertIn("TASK-1", run(self.dir, "list").stdout)
        r = run(self.dir, "set", "1", "-s", "Done", "--by", "grace", check=False)
        self.assertEqual(r.returncode, 2)
        self.assertIn("newer than this aw", r.stderr)
        r = run(self.dir, "check", check=False)
        self.assertIn("newer than this aw", r.stdout)

    def test_unmarked_refuses_writes_and_says_how_to_fix(self):
        self.mark("")
        r = run(self.dir, "comment", "1", "hi", "--by", "grace", check=False)
        self.assertEqual(r.returncode, 2)
        self.assertIn("aw_format: %d" % aw.AW_FORMAT, r.stderr)


class TestBacklogWrapper(Base):
    def test_runs_backlog_inside_the_workspace(self):
        fake = self.dir / "bin"
        fake.mkdir()
        (fake / "backlog").write_text("#!/bin/sh\npwd\necho \"$@\"\n")
        (fake / "backlog").chmod(0o755)
        sub = self.dir / "src"
        sub.mkdir()
        r = run(sub, "backlog", "task", "list", "--plain",
                env={"PATH": "%s:%s" % (fake, os.environ["PATH"])})
        lines = r.stdout.splitlines()
        self.assertEqual(Path(lines[0]).resolve(), (self.dir / ".agents-workspace").resolve())
        self.assertEqual(lines[1], "task list --plain")

    def test_missing_backlog_is_explained(self):
        r = run(self.dir, "backlog", "browser", env={"PATH": "/nonexistent"}, check=False)
        self.assertEqual(r.returncode, 2)
        self.assertIn("not installed", r.stderr)


def hook(cwd, event, payload, env=None):
    e = dict(os.environ)
    e.pop("AW_AGENT", None)
    e.update(env or {})
    return subprocess.run([sys.executable, str(AW), "hook", "claude-code", event], cwd=cwd, env=e,
                          input=json.dumps(payload), capture_output=True, text=True)


class TestClaudeCodeHooks(Base):
    def setUp(self):
        super().setUp()
        run(self.dir, "new", "Fit the curve", "--ac", "converges", "--by", "grace")
        run(self.dir, "new", "Write the note", "-s", "Help Needed", "--by", "grace")
        self.base = {"session_id": "s1", "cwd": str(self.dir)}

    def test_session_start_gives_context_and_records_round(self):
        r = hook(self.dir, "session-start", dict(self.base, hook_event_name="SessionStart"))
        self.assertEqual(r.returncode, 0)
        out = json.loads(r.stdout)
        ctx = out["hookSpecificOutput"]["additionalContext"]
        self.assertEqual(out["hookSpecificOutput"]["hookEventName"], "SessionStart")
        self.assertIn("agents workspace", ctx)
        self.assertIn("Open tasks: 2", ctx)
        self.assertIn("waiting on the user: 1", ctx)
        self.assertIn("TASK-1", ctx)
        self.assertTrue(out["systemMessage"].startswith("aw: 2 open \u00b7 0 in progress \u00b7 1 waiting on you"))
        self.assertIn("since claude's last round", out["systemMessage"])
        out = json.loads(hook(self.dir, "session-start", dict(self.base, hook_event_name="SessionStart")).stdout)
        self.assertIn("No changes since claude's last round", out["hookSpecificOutput"]["additionalContext"])
        self.assertEqual(out["systemMessage"], "aw: 2 open \u00b7 0 in progress \u00b7 1 waiting on you")

    def test_session_start_warns_on_format_problems(self):
        wsmd = self.dir / ".agents-workspace" / "WORKSPACE.md"
        wsmd.write_text(wsmd.read_text().replace("aw_format: %d" % aw.AW_FORMAT, "aw_format: %d" % (aw.AW_FORMAT + 1)))
        out = json.loads(hook(self.dir, "session-start", self.base).stdout)
        self.assertIn("newer than this aw; update aw", out["systemMessage"])
        self.assertIn("Update aw", out["hookSpecificOutput"]["additionalContext"])
        old = Path(tempfile.mkdtemp(prefix="aw-old-"))
        try:
            (old / ".agents-workspace").mkdir()
            (old / ".agents-workspace" / "task-plan.md").write_text("x\n")
            out = json.loads(hook(old, "session-start", {"cwd": str(old)}).stdout)
            self.assertIn("format 1", out["systemMessage"])
            self.assertIn("aw migrate", out["hookSpecificOutput"]["additionalContext"])
        finally:
            shutil.rmtree(old)

    def test_silent_outside_a_workspace_and_on_bad_input(self):
        other = Path(tempfile.mkdtemp(prefix="aw-none-"))
        try:
            r = hook(other, "session-start", {"cwd": str(other)})
            self.assertEqual((r.returncode, r.stdout), (0, ""))
        finally:
            shutil.rmtree(other)
        e = dict(os.environ)
        r = subprocess.run([sys.executable, str(AW), "hook", "claude-code", "post-tool"], cwd=self.dir,
                           input="not json", capture_output=True, text=True, env=e)
        self.assertEqual(r.returncode, 0)

    def create(self, hid, subject):
        return hook(self.dir, "post-tool", dict(self.base, tool_name="TaskCreate",
                    tool_input={"subject": subject}, tool_response={"task": {"id": hid, "subject": subject}}))

    def test_subagent_is_named_in_the_journal(self):
        self.create("1", "TASK-1 Fit the curve")
        hook(self.dir, "post-tool", dict(self.base, tool_name="TaskUpdate", agent_id="a1", agent_type="jarvis",
                                         tool_input={"taskId": "1", "status": "in_progress"}))
        self.assertIn("| jarvis | claude-code | TASK-1 |", self.journal()[-1])

    def test_in_progress_is_mirrored_and_completion_needs_aw_done(self):
        self.assertEqual(self.create("1", "TASK-1 Fit the curve").stdout, "")
        r = hook(self.dir, "post-tool", dict(self.base, tool_name="TaskUpdate",
                 tool_input={"taskId": "1", "status": "in_progress"}))
        self.assertIn("set to In Progress", r.stdout)
        _, fm, _ = self.ws.get_task("1")
        self.assertEqual(fm["status"], "In Progress")
        self.assertIn("| claude | claude-code | TASK-1 |", self.journal()[-1])
        done = dict(self.base, tool_name="TaskUpdate", tool_input={"taskId": "1", "status": "completed"})
        r = hook(self.dir, "pre-tool", done)
        self.assertEqual(r.returncode, 2)
        self.assertIn("not Done", r.stderr)
        run(self.dir, "set", "1", "--check-ac", "1", "--summary", "ok", "-s", "Done", "--by", "claude")
        self.assertEqual(hook(self.dir, "pre-tool", done).returncode, 0)

    def test_unknown_id_and_plain_items(self):
        self.assertIn("not an aw task", self.create("9", "TASK-99 Nothing").stdout)
        self.assertEqual(self.create("10", "run the tests").stdout, "")
        r = hook(self.dir, "pre-tool", dict(self.base, tool_name="TaskUpdate",
                 tool_input={"taskId": "10", "status": "completed"}))
        self.assertEqual(r.returncode, 0)

    def test_agent_name_from_env_and_stop_warning(self):
        self.create("1", "TASK-1 Fit the curve")
        hook(self.dir, "post-tool", dict(self.base, tool_name="TaskUpdate",
             tool_input={"taskId": "1", "status": "in_progress"}), env={"AW_AGENT": "jarvis"})
        self.assertIn("| jarvis | claude-code | TASK-1 |", self.journal()[-1])
        path, fm, body = self.ws.get_task("1")
        path.write_text(path.read_text().replace("Fit the curve", "Fit the curves"))
        r = hook(self.dir, "stop", dict(self.base, hook_event_name="Stop"))
        self.assertIn("edited outside aw", json.loads(r.stdout)["systemMessage"])

    def test_install_merges_once_with_backup(self):
        cfg = self.dir / "settings.json"
        cfg.write_text(json.dumps({"model": "x", "env": {"A": "1"},
                                   "hooks": {"Stop": [{"hooks": [{"type": "command", "command": "say hi"}]}]}}))
        cmds = ["--commands-dir", str(self.dir / "commands")]
        r = run(self.dir, "hook", "claude-code", "install", "--settings", str(cfg), "--dry-run", *cmds)
        self.assertIn("would add", r.stdout)
        self.assertEqual(json.loads(cfg.read_text())["model"], "x")
        self.assertNotIn("PreToolUse", cfg.read_text())
        r = run(self.dir, "hook", "claude-code", "install", "--settings", str(cfg), *cmds)
        self.assertIn("backup:", r.stdout)
        cmd = (self.dir / "commands" / "tasks.md").read_text()
        self.assertIn("allowed-tools: Bash(python3:*)", cmd)
        ho = (self.dir / "commands" / "hand-off.md").read_text()
        self.assertIn('handoff --by "${AW_AGENT:-claude}" --harness claude-code', ho)
        self.assertIn('aw.py" board $ARGUMENTS`', cmd)
        d = json.loads(cfg.read_text())
        self.assertEqual(d["model"], "x")
        self.assertEqual(d["env"], {"A": "1", "CLAUDE_CODE_ENABLE_TODO_TOOLS": "1"})
        self.assertEqual(len(d["hooks"]["Stop"]), 2)
        self.assertEqual(d["hooks"]["Stop"][0]["hooks"][0]["command"], "say hi")
        r = run(self.dir, "hook", "claude-code", "install", "--settings", str(cfg), *cmds)
        self.assertIn("already installed", r.stdout)
        self.assertEqual(len(json.loads(cfg.read_text())["hooks"]["Stop"]), 2)
        self.assertEqual(len(list(self.dir.glob("settings.json.bak-*"))), 1)

    def test_settings_block_is_valid_json(self):
        r = run(self.dir, "hook", "claude-code", "settings")
        d = json.loads(r.stdout)
        self.assertEqual(d["env"]["CLAUDE_CODE_ENABLE_TODO_TOOLS"], "1")
        self.assertEqual(sorted(d["hooks"]), ["PostToolUse", "PreToolUse", "SessionStart", "Stop"])


def ochook(cwd, event, payload):
    e = dict(os.environ)
    e.pop("AW_AGENT", None)
    return subprocess.run([sys.executable, str(AW), "hook", "opencode", event], cwd=cwd, env=e,
                          input=json.dumps(payload), capture_output=True, text=True)


class TestOpencodeHooks(Base):
    def setUp(self):
        super().setUp()
        run(self.dir, "new", "Fit the curve", "--ac", "converges", "--by", "grace")
        run(self.dir, "new", "Write the note", "-s", "Help Needed", "--by", "grace")
        self.cwd = {"cwd": str(self.dir)}

    def test_status_is_read_only(self):
        before = len(self.journal())
        out = json.loads(ochook(self.dir, "status", self.cwd).stdout)
        self.assertEqual(out["line"], "aw: 2 open \u00b7 0 in progress \u00b7 1 waiting on you")
        self.assertEqual(len(self.journal()), before)
        self.assertFalse((self.dir / ".agents-workspace" / ".aw" / "rounds.json").exists())

    def test_session_start_uses_agent_name(self):
        out = json.loads(ochook(self.dir, "session-start", dict(self.cwd, agent="jarvis")).stdout)
        self.assertIn("--by jarvis --harness opencode", out["context"])
        self.assertIn("todowrite", out["context"])
        self.assertIn("jarvis", json.loads((self.dir / ".agents-workspace/.aw/rounds.json").read_text()))

    def test_todowrite_in_progress_and_completion(self):
        todos = [{"content": "TASK-1 Fit the curve", "status": "in_progress", "priority": "high"},
                 {"content": "read the paper", "status": "completed", "priority": "low"}]
        r = ochook(self.dir, "todo-before", dict(self.cwd, agent="jarvis", input={"todos": todos}))
        self.assertEqual(r.returncode, 0)
        out = json.loads(ochook(self.dir, "todo-after", dict(self.cwd, agent="jarvis", input={"todos": todos})).stdout)
        self.assertEqual(out["notes"], ["aw: TASK-1 set to In Progress."])
        self.assertIn("| jarvis | opencode | TASK-1 |", self.journal()[-1])
        todos[0]["status"] = "completed"
        r = ochook(self.dir, "todo-before", dict(self.cwd, agent="jarvis", input={"todos": todos}))
        self.assertEqual(r.returncode, 2)
        self.assertIn("TASK-1 is In Progress in aw", r.stderr)
        run(self.dir, "set", "1", "--check-ac", "1", "--summary", "ok", "-s", "Done", "--by", "jarvis")
        self.assertEqual(ochook(self.dir, "todo-before", dict(self.cwd, input={"todos": todos})).returncode, 0)

    def test_plugin_files_are_written(self):
        d = self.dir / "plug"
        run(self.dir, "hook", "opencode", "plugin", "--dir", str(d))
        self.assertEqual(sorted(p.name for p in d.iterdir()), ["aw-shared.ts", "index.ts", "tui.ts"])
        self.assertIn('ctx.session.hook("context"', (d / "index.ts").read_text())
        self.assertIn('const INSTALLED_BY = "%s"' % AW.resolve(), (d / "aw-shared.ts").read_text())
        for name in ("index.ts", "tui.ts"):
            self.assertNotIn("from \"@opencode", (d / name).read_text())
        self.assertIn('"\\u26a0"', (d / "tui.ts").read_text())


class TestOpencodeInstall(unittest.TestCase):
    CFG = """{
  "$schema": "https://opencode.ai/config.json",
  // a comment with "plugins": [ inside
  "agents": { "x": { "experimental": { "y": 1 } } },
  "plugins": [
    "a-plugin",
    // "old-plugin",
  ],
}
"""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="aw-oc-"))
        self.cfg = self.dir / "opencode.jsonc"
        self.cfg.write_text(self.CFG)

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def install(self, *extra, cwd=None):
        return run(cwd or self.dir, "hook", "opencode", "install", "--config", str(self.cfg), *extra)

    def test_install_keeps_comments_and_is_idempotent(self):
        r = self.install("--dry-run")
        self.assertIn("would change", r.stdout)
        self.assertEqual(self.cfg.read_text(), self.CFG)
        self.install()
        text = self.cfg.read_text()
        d = aw.jsonc_load(text)
        self.assertEqual(d["experimental"], {"todo": True})
        self.assertEqual(d["plugins"], ["a-plugin"])  # found automatically in <config>/plugins/aw
        self.assertEqual(d["agents"]["x"]["experimental"], {"y": 1})
        self.assertIn('// "old-plugin",', text)
        self.assertIn('// a comment with "plugins": [ inside', text)
        self.assertEqual(sorted(p.name for p in (self.dir / "plugins" / "aw").iterdir()),
                         ["aw-shared.ts", "index.ts", "tui.ts"])
        cmd = (self.dir / "commands" / "tasks.md").read_text()
        self.assertIn('!`python3 "%s" board $ARGUMENTS`' % AW.resolve(), cmd)
        self.assertNotIn("allowed-tools", cmd)
        self.assertIn("handoff --harness opencode", (self.dir / "commands" / "hand-off.md").read_text())
        self.assertIn("already installed", self.install().stdout)
        self.assertEqual(len(list(self.dir.glob("opencode.jsonc.bak-*"))), 1)

    def test_unrelated_tasks_command_is_not_overwritten(self):
        (self.dir / "commands").mkdir()
        (self.dir / "commands" / "tasks.md").write_text("my own command\n")
        r = run(self.dir, "hook", "opencode", "install", "--config", str(self.cfg), check=False)
        self.assertIn("not the aw /tasks command", r.stderr)
        self.assertEqual((self.dir / "commands" / "tasks.md").read_text(), "my own command\n")
        self.assertEqual(self.cfg.read_text(), self.CFG)

    def test_old_plugin_entry_is_removed(self):
        self.cfg.write_text(self.CFG.replace('"a-plugin",', '"/old/place/plugins/aw",\n    "a-plugin",'))
        r = self.install()
        self.assertIn("removed plugin entry /old/place/plugins/aw", r.stdout)
        text = self.cfg.read_text()
        self.assertEqual(aw.jsonc_load(text)["plugins"], ["a-plugin"])
        self.assertIn('// "old-plugin",', text)
        self.assertIn("already installed", self.install().stdout)

    def test_existing_experimental_block_and_explicit_ref(self):
        self.cfg.write_text('{\n  "experimental": {\n    "mcp_skills": true\n  }\n}\n')
        self.install("--plugin-ref", "/Users/me/.config/opencode/plugins/aw")
        d = aw.jsonc_load(self.cfg.read_text())
        self.assertEqual(d["experimental"], {"todo": True, "mcp_skills": True})
        self.assertEqual(d["plugins"], ["/Users/me/.config/opencode/plugins/aw"])

    def test_refuses_todo_false_and_bad_json(self):
        self.cfg.write_text('{"experimental": {"todo": false}}')
        r = run(self.dir, "hook", "opencode", "install", "--config", str(self.cfg), check=False)
        self.assertIn("change it to true by hand", r.stderr)
        self.cfg.write_text('{"plugins": [}')
        r = run(self.dir, "hook", "opencode", "install", "--config", str(self.cfg), check=False)
        self.assertIn("not valid JSONC", r.stderr)
        self.assertEqual(self.cfg.read_text(), '{"plugins": [}')


def omphook(cwd, event, payload):
    e = dict(os.environ)
    e.pop("AW_AGENT", None)
    return subprocess.run([sys.executable, str(AW), "hook", "omp", event], cwd=cwd, env=e,
                          input=json.dumps(payload), capture_output=True, text=True)


def omp_list(*statuses):
    names = ["TASK-1 Fit", "TASK-2 Note", "plain step"]
    return [{"name": "Work", "tasks": [{"content": n, "status": s} for n, s in zip(names, statuses)]}]


class TestOmpHooks(Base):
    def setUp(self):
        super().setUp()
        run(self.dir, "new", "Fit", "--ac", "c", "--by", "grace")
        run(self.dir, "new", "Note", "--by", "grace")
        self.cwd = {"cwd": str(self.dir)}

    def test_agent_done_refused_until_aw_done(self):
        r = omphook(self.dir, "todo-apply", dict(self.cwd, previous=omp_list("in_progress", "pending", "pending"),
                                                 next=omp_list("completed", "pending", "completed")))
        self.assertEqual(r.returncode, 2)
        self.assertIn("TASK-1 is To Do in aw", r.stderr)
        run(self.dir, "set", "1", "--check-ac", "1", "--summary", "ok", "-s", "Done", "--by", "omp")
        r = omphook(self.dir, "todo-apply", dict(self.cwd, previous=omp_list("in_progress", "pending", "pending"),
                                                 next=omp_list("completed", "pending", "completed")))
        self.assertEqual(r.returncode, 0)

    def test_replace_records_agent_and_user_changes(self):
        first = omphook(self.dir, "todo-replace", dict(self.cwd, previous=None, phases=omp_list("in_progress", "pending", "x")))
        self.assertEqual(json.loads(first.stdout)["notes"], [])  # no baseline yet: nothing recorded
        omphook(self.dir, "todo-replace", dict(self.cwd, by="agent", previous=omp_list("pending", "pending", "x"),
                                               phases=omp_list("in_progress", "pending", "x")))
        self.assertIn("| omp | omp | TASK-1 | status: To Do -> In Progress", self.journal()[-1])
        omphook(self.dir, "todo-replace", dict(self.cwd, by="user", previous=omp_list("in_progress", "pending", "x"),
                                               phases=omp_list("in_progress", "completed", "x")))
        _, fm, body = self.ws.get_task("2")
        self.assertEqual(fm["status"], "Done")
        self.assertIn("Marked done by the user", aw.get_section(body, "FINAL_SUMMARY"))
        self.assertIn("| user | omp | TASK-2 |", self.journal()[-1])
        omphook(self.dir, "todo-replace", dict(self.cwd, by="user", previous=omp_list("in_progress", "completed", "x"),
                                               phases=omp_list("abandoned", "completed", "x")))
        self.assertEqual(self.ws.get_task("1")[1]["status"], "In Progress")
        self.assertIn("comment: dropped from the omp todo list by the user", self.journal()[-1])

    def test_id_in_phase_name_as_typed_with_todo_append(self):
        def ph(*sts):
            return [{"name": "TASK-2", "tasks": [{"content": "Note step %d" % i, "status": x} for i, x in enumerate(sts)]}]
        omphook(self.dir, "todo-replace", dict(self.cwd, by="user", previous=ph("pending", "pending"),
                                               phases=ph("completed", "pending")))
        self.assertEqual(self.ws.get_task("2")[1]["status"], "To Do")  # not all todos of TASK-2 done
        omphook(self.dir, "todo-replace", dict(self.cwd, by="user", previous=ph("completed", "pending"),
                                               phases=ph("completed", "completed")))
        self.assertEqual(self.ws.get_task("2")[1]["status"], "Done")
        self.assertIn("| user | omp | TASK-2 |", self.journal()[-1])

    def test_session_start_and_status(self):
        out = json.loads(omphook(self.dir, "session-start", self.cwd).stdout)
        self.assertIn("--by omp --harness omp", out["context"])
        self.assertIn("/todo edits", out["context"])
        self.assertTrue(json.loads(omphook(self.dir, "status", self.cwd).stdout)["line"].startswith("aw: 2 open"))


class TestOmpInstall(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="aw-omp-"))

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def install(self, check=True):
        return run(self.dir, "hook", "omp", "install", "--agent-dir", str(self.dir), check=check)

    def test_fresh_install_and_idempotent(self):
        r = self.install()
        self.assertIn("todo.backend: aw", r.stdout)
        self.assertEqual((self.dir / "config.yml").read_text(), "todo:\n  backend: aw\n")
        self.assertFalse((self.dir / "skills").exists())  # omp reads ~/.agents/skills itself
        ext = (self.dir / "extensions" / "aw" / "aw-shared.ts").read_text()
        self.assertIn('const INSTALLED_BY = "%s"' % AW.resolve(), ext)
        self.assertIn('[AW, "hook", "omp", event]', ext)
        self.assertIn("already installed", self.install().stdout)

    def test_old_skill_link_is_removed(self):
        (self.dir / "skills").mkdir()
        (self.dir / "skills" / "agents-workspace").symlink_to(AW.parent.parent, target_is_directory=True)
        r = self.install()
        self.assertIn("removed skill link", r.stdout)
        self.assertFalse((self.dir / "skills" / "agents-workspace").exists())

    def test_existing_config_variants(self):
        cases = [
            ("theme: dark\ntodo:\n  reminders: true\n", "theme: dark\ntodo:\n  backend: aw\n  reminders: true\n"),
            ("todo:\n    backend: native  # default\n", "todo:\n    backend: aw\n"),
            ("todo.backend: native\n", "todo.backend: aw\n"),
            ("model: x", "model: x\ntodo:\n  backend: aw\n"),
        ]
        for before, after in cases:
            (self.dir / "config.yml").write_text(before)
            self.install()
            self.assertEqual((self.dir / "config.yml").read_text(), after, before)
        self.assertTrue(list(self.dir.glob("config.yml.bak-*")))

    def test_other_backend_is_not_overwritten(self):
        (self.dir / "config.yml").write_text("todo:\n  backend: linear\n")
        r = self.install(check=False)
        self.assertIn("change it to aw by hand", r.stderr)
        self.assertEqual((self.dir / "config.yml").read_text(), "todo:\n  backend: linear\n")
        self.assertFalse((self.dir / "extensions").exists())


class TestInstall(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp(prefix="aw-home-"))

    def tearDown(self):
        shutil.rmtree(self.home, ignore_errors=True)

    def install(self, *extra, check=True, path=None):
        env = {"PATH": path or os.environ["PATH"]}
        return run(self.home, "install", "--home", str(self.home), *extra, env=env, check=check)

    def target(self):
        return self.home / ".agents" / "skills" / "agents-workspace"

    def test_opencode_only_machine_gets_nothing_in_claude(self):
        (self.home / ".config" / "opencode").mkdir(parents=True)
        r = self.install(path="/usr/bin:/bin")  # no aw command on PATH, whatever this machine has
        self.assertEqual((self.target() / "SKILL.md").read_text(), aw.SKILL_MD)
        self.assertTrue(os.access(self.target() / "scripts" / "aw.py", os.X_OK))
        self.assertFalse((self.home / ".local").exists())  # no command unless asked for
        self.assertFalse((self.home / ".claude").exists())
        self.assertIn("aw hook opencode install", r.stdout)
        self.assertNotIn("claude-code", r.stdout)
        self.assertIn("aw install command --path", r.stdout)
        self.assertIn("already installed", self.install().stdout)

    def test_install_command_writes_a_wrapper_where_asked(self):
        self.install()
        shared = self.target() / "scripts" / "aw.py"
        bindir = self.home / "mybin"
        r = run(self.home, "install", "command", check=False)
        self.assertIn("--path DIR", r.stderr)
        r = run(self.home, "install", "command", "--path", str(bindir), check=False)
        self.assertIn("is not a folder", r.stderr)
        bindir.mkdir()
        r = subprocess.run([sys.executable, str(shared), "install", "command", "--path", str(bindir)],
                           capture_output=True, text=True, env=dict(os.environ, PATH="/usr/bin:/bin"))
        self.assertIn("wrote %s" % (bindir / "aw"), r.stdout)
        self.assertIn("not on your PATH", r.stdout)
        cmd = bindir / "aw"
        self.assertIn('exec python3 "%s" "$@"' % shared.resolve(), cmd.read_text())
        self.assertTrue(os.access(cmd, os.X_OK))
        out = subprocess.run([str(cmd), "skill"], capture_output=True, text=True).stdout
        self.assertEqual(out, aw.SKILL_MD)
        r = subprocess.run([sys.executable, str(shared), "install", "command", "--path", str(bindir)],
                           capture_output=True, text=True)
        self.assertIn("already installed", r.stdout)

    def test_install_command_replaces_old_link_but_not_foreign_files(self):
        bindir = self.home / "bin"
        bindir.mkdir()
        (bindir / "aw").symlink_to(AW)
        r = run(self.home, "install", "command", "--path", str(bindir))
        self.assertIn("replaced the old link", r.stdout)
        self.assertFalse((bindir / "aw").is_symlink())
        (bindir / "aw").write_text("#!/bin/sh\necho mine\n")
        r = run(self.home, "install", "command", "--path", str(bindir), check=False)
        self.assertIn("was not written by aw", r.stderr)
        self.assertEqual((bindir / "aw").read_text(), "#!/bin/sh\necho mine\n")

    def test_existing_claude_copy_is_moved_aside_and_linked(self):
        old = self.home / ".claude" / "skills" / "agents-workspace"
        (old / "scripts").mkdir(parents=True)
        (old / "SKILL.md").write_text("---\nname: agents-workspace\n---\nold\n")
        (old / "scripts" / "aw.py").write_text("old")
        r = self.install()
        self.assertIn("moved the old copy", r.stdout)
        self.assertTrue(old.is_symlink())
        self.assertEqual((old / "SKILL.md").read_text(), aw.SKILL_MD)
        backups = list((self.home / ".agents" / "backup").iterdir())
        self.assertEqual(len(backups), 1)
        self.assertEqual((backups[0] / "scripts" / "aw.py").read_text(), "old")
        self.assertIn("aw hook claude-code install", r.stdout)

    def test_foreign_folders_are_never_touched(self):
        other = self.home / ".claude" / "skills" / "agents-workspace"
        other.mkdir(parents=True)
        (other / "SKILL.md").write_text("---\nname: something-else\n---\n")
        r = self.install(check=False)
        self.assertIn("is not aw's skill", r.stderr)
        self.assertFalse(self.target().exists())


    def test_hooks_installed_from_the_shared_copy_point_at_it(self):
        self.install()
        shared = self.target() / "scripts" / "aw.py"
        cfg = self.home / "settings.json"
        cfg.write_text(json.dumps({"hooks": {"Stop": [{"hooks": [{"type": "command",
            "command": 'python3 "/old/place/aw.py" hook claude-code stop'}]}]}}))
        r = subprocess.run([sys.executable, str(shared), "hook", "claude-code", "install", "--settings", str(cfg),
                            "--commands-dir", str(self.home / "cmds")], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("Stop hook now calls %s" % shared.resolve(), r.stdout)
        d = json.loads(cfg.read_text())
        self.assertEqual(len(d["hooks"]["Stop"]), 1)
        self.assertEqual(d["hooks"]["Stop"][0]["hooks"][0]["command"], 'python3 "%s" hook claude-code stop' % shared.resolve())


class TestHandoff(Base):
    def test_lists_what_this_session_touched(self):
        run(self.dir, "new", "Old", "--by", "grace")
        run(self.dir, "new", "Mine", "--ac", "a", "--ac", "b", "--by", "grace")
        run(self.dir, "new", "Untouched", "--by", "grace")
        run(self.dir, "round", "--by", "jarvis", "--harness", "opencode")
        run(self.dir, "set", "2", "-s", "In Progress", "-a", "jarvis", "--check-ac", "1", "--by", "jarvis", "--harness", "opencode")
        run(self.dir, "comment", "1", "looked at it", "--by", "jarvis", "--harness", "opencode")
        out = run(self.dir, "handoff", "--harness", "opencode").stdout
        self.assertIn("# Hand-off: jarvis (opencode)", out)
        self.assertIn("TASK-2 Mine · In Progress · @jarvis · open criteria: 2", out)
        self.assertIn("TASK-1 Old · To Do", out)
        self.assertNotIn("TASK-3", out)
        self.assertIn("--by jarvis --harness opencode", out)
        before = len(self.journal())
        run(self.dir, "handoff", "--by", "jarvis")
        self.assertEqual(len(self.journal()), before)  # read-only

    def test_nothing_to_hand_off(self):
        run(self.dir, "round", "--by", "omp", "--harness", "omp")
        self.assertIn("nothing to hand off", run(self.dir, "handoff", "--by", "omp", "--harness", "omp").stdout)


class TestVersion(unittest.TestCase):
    def test_version_everywhere(self):
        r = subprocess.run([sys.executable, str(AW), "--version"], capture_output=True, text=True)
        self.assertEqual(r.stdout.strip(), "aw %s (workspace format %d, Backlog.md format %s)"
                         % (aw.AW_VERSION, aw.AW_FORMAT, aw.BACKLOG_FORMAT_VERSION))
        self.assertRegex(aw.AW_VERSION, r"^\d+\.\d+\.\d+$")
        readme = (HERE.parent / "README.md").read_text()
        self.assertIn("### %s" % aw.AW_VERSION, readme)  # the changelog names the current version
        for text in list(aw.OPENCODE_PLUGIN_FILES.values())[:2] + [aw.omp_files()["index.ts"],
                                                                  aw.tasks_command("/x", "opencode"),
                                                                  aw.handoff_command("/x", "claude-code")]:
            self.assertIn("aw-version: %s" % aw.AW_VERSION, text)

    def test_upgrade_is_reported(self):
        d = Path(tempfile.mkdtemp(prefix="aw-ver-"))
        try:
            cmds = d / "commands"
            cmds.mkdir()
            (cmds / "tasks.md").write_text(aw.TASKS_COMMAND_MARK + "\n<!-- aw-version: 0.9.0 -->\nold\n")
            cfg = d / "opencode.jsonc"
            cfg.write_text('{"experimental": {"todo": true}}\n')
            r = run(d, "hook", "opencode", "install", "--config", str(cfg))
            self.assertIn("/tasks command in %s (updated from 0.9.0 to %s)" % (cmds / "tasks.md", aw.AW_VERSION), r.stdout)
            self.assertEqual(aw.installed_version(AW), aw.AW_VERSION)
            bindir = d / "bin"
            bindir.mkdir()
            (bindir / "aw").write_text("#!/bin/sh\n%s (aw-version: 0.9.0)\nexec python3 /old/aw.py \"$@\"\n" % aw.AW_COMMAND_MARK)
            r = run(d, "install", "command", "--path", str(bindir))
            self.assertIn("updated from 0.9.0 to %s" % aw.AW_VERSION, r.stdout)
        finally:
            shutil.rmtree(d)


class TestSkillInstall(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="aw-skill-"))

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_skill_file_in_repo_matches_embedded_text(self):
        repo_skill = AW.parent.parent / "SKILL.md"
        self.assertEqual(repo_skill.read_text(encoding="utf-8"), aw.SKILL_MD)
        self.assertEqual(run(self.dir, "skill").stdout, aw.SKILL_MD)

    def test_install_from_single_file(self):
        lone = self.dir / "aw.py"
        shutil.copy(AW, lone)
        skills = self.dir / "skills"
        r = subprocess.run([sys.executable, str(lone), "skill", "--install", str(skills)],
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual((skills / "agents-workspace" / "SKILL.md").read_text(), aw.SKILL_MD)
        installed = skills / "agents-workspace" / "scripts" / "aw.py"
        self.assertEqual(installed.read_text(), AW.read_text())
        r = subprocess.run([sys.executable, str(lone), "skill", "--install", str(skills)],
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 2)
        self.assertIn("--force", r.stderr)
        r = subprocess.run([sys.executable, str(installed), "skill", "--install", str(skills), "--force"],
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)


V1_FILES = {
    ".agents-workspace/project-memory.md": "# Project Memory\n\nRust project.\n",
    ".agents-workspace/project-plan.md": (
        "# Project Plan\n\n| # | Task | Owner | Status | Notes |\n|---|---|---|---|---|\n"
        "| 1 | Build site | unassigned | todo | plan Task 1 |\n"
        "| \u2014 | Design doc | grace | **approved** | spec.md |\n\n## Standing decisions\n\n- HTML only.\n"),
    ".agents-workspace/task-plan.md": (
        "# Task Plan\n\nIntro.\n\n| id | task | assigned | dependsOn | status |\n|---|---|---|---|---|\n"
        "| t1 | Build site \u2014 plan Task 1 | jarvis | \u2014 | **complete** \u2014 commit abc |\n"
        "| t2 | Check links | jarvis | t1 | pending |\n\n## t1 \u2014 acceptance\n\n1. builds \u2014 PASS\n2. no warnings \u2014 pending\n"),
    ".agents-workspace/project-summary.md": (
        "# Summary\n\n## 2026-11-17 \u2014 Second (Grace Hopper \u2192 jarvis)\n\n**Actions:**\n- t2 started\n\n"
        "## 2026-11-16 \u2014 First (Grace Hopper)\n\n- set up t1\n"),
    ".agents-workspace/agents/grace-hopper/context.md": "# Grace context\n",
    ".agents-workspace/agents/jarvis/tasks.md": (
        "# Tasks \u2014 Jarvis\n\n## Done\n- [x] Task 1: scaffold\n- [ ] Task 2: fix slow step \u2190 DONE: chunked\n"),
    ".agents-workspace/work/plan.md": (
        "# Plan\n\n### Task J0: freeze API (jarvis, S, no dependency)\nDo it.\n\n"
        "### Task J1: metrics (jarvis, M, depends on J0)\nThen this.\n"),
    ".agents-workspace/review/review-A.md": "# Review A\n\n- Date: 2026-11-17\n- Reviewer: Robert Boyle\n",
    ".superpowers/sdd/run-1/progress.md": "# SDD ledger\n",
}


class TestMigration(unittest.TestCase):
    def setUp(self):
        self.base = Path(tempfile.mkdtemp(prefix="aw-mig-"))
        self.proj = self.base / "proj"
        for rel, text in V1_FILES.items():
            p = self.proj / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text, encoding="utf-8")
        self.before = {rel: (self.proj / rel).read_bytes() for rel in V1_FILES}

    def tearDown(self):
        shutil.rmtree(self.base, ignore_errors=True)

    def migrate(self, *extra, check=True):
        return run(self.base, "migrate", str(self.proj), "--preview", str(self.base / "preview"), *extra, check=check)

    def test_dry_run_leaves_project_untouched_and_passes_check(self):
        out = self.migrate().stdout
        self.assertIn("preview written", out)
        for rel, data in self.before.items():
            self.assertEqual((self.proj / rel).read_bytes(), data)
        self.assertEqual(sorted(p.name for p in (self.proj / ".agents-workspace").iterdir()),
                         ["agents", "project-memory.md", "project-plan.md", "project-summary.md",
                          "review", "task-plan.md", "work"])
        self.assertEqual(run(self.base / "preview", "check").stdout.strip(), "ok")

    def test_every_file_copied_unchanged_to_legacy(self):
        self.migrate()
        ws = self.base / "preview" / ".agents-workspace"
        for rel, data in self.before.items():
            self.assertEqual((ws / "legacy-v1" / rel).read_bytes(), data, rel)

    def test_mapping(self):
        self.migrate()
        w = aw.Workspace(self.base / "preview")
        tasks = {fm["title"]: fm for _, fm, _ in w.load_tasks().values()}
        self.assertEqual(tasks["Build site \u2014 plan Task 1"]["status"], "Unknown")  # conflict todo/complete
        self.assertEqual(tasks["Check links"]["status"], "To Do")
        self.assertEqual(tasks["Check links"]["dependencies"], [tasks["Build site \u2014 plan Task 1"]["id"]])
        self.assertEqual(tasks["Design doc"]["status"], "Done")
        self.assertEqual(tasks["Task 1: scaffold"]["status"], "Done")
        self.assertEqual(tasks["Task 2: fix slow step"]["status"], "Unknown")
        self.assertEqual(tasks["J0 freeze API"]["status"], "Unknown")
        self.assertEqual(tasks["J0 freeze API"]["assignee"][0], "@user")
        self.assertNotIn("@user", tasks["Check links"]["assignee"])
        self.assertEqual(tasks["J1 metrics"]["dependencies"], [tasks["J0 freeze API"]["id"]])
        ws = w.ws
        self.assertTrue((ws / "agents/grace/notes.md").exists())
        self.assertTrue((ws / "agents/robert/reviews/review-2026-11-17/review-A.md").exists())
        self.assertTrue((ws / "agents/grace/sdd/run-1/progress.md").exists())
        report = (ws / "MIGRATION.md").read_text()
        self.assertIn("marked Unknown, both kept", report)
        self.assertIn("no recorded status", report)
        lines = w.journal_lines()
        self.assertTrue(lines[0].startswith("2026-11-16T00:00:00Z | grace | legacy"))
        self.assertTrue(any("t2 started" in l and "| TASK-" in l for l in lines))

    def test_apply_in_place_moves_originals_after_checks(self):
        r = run(self.base, "migrate", str(self.proj), "--apply")
        self.assertIn("migrated in place", r.stdout)
        ws = self.proj / ".agents-workspace"
        for rel, data in self.before.items():
            self.assertEqual((ws / "legacy-v1" / rel).read_bytes(), data, rel)
            if rel.startswith(".agents-workspace/"):
                self.assertFalse((self.proj / rel).exists(), rel)
            else:
                self.assertEqual((self.proj / rel).read_bytes(), data, rel)  # outside: left in place
        self.assertFalse((ws / "agents" / "grace-hopper").exists())
        self.assertEqual(run(self.proj, "check").stdout.strip(), "ok")
        self.assertIn("originals moved into legacy-v1", aw.Workspace(self.proj).journal_lines()[-1])
        run(self.proj, "set", "1", "-s", "To Do", "--by", "user")
        r = run(self.base, "migrate", str(self.proj), "--apply", check=False)
        self.assertIn("already format 2", r.stderr)

    def test_guards(self):
        r = run(self.base, "migrate", str(self.proj), "--preview", str(self.proj / "x"), check=False)
        self.assertIn("outside the project", r.stderr)
        r = self.migrate("--apply", check=False)
        self.assertIn("not both", r.stderr)
        self.migrate()
        r = self.migrate(check=False)
        self.assertIn("not empty", r.stderr)


@unittest.skipUnless(shutil.which("backlog"), "Backlog.md not installed")
class TestBacklogCompatibility(Base):
    def bl(self, *args):
        return subprocess.run(["backlog"] + list(args), cwd=self.dir / ".agents-workspace",
                              capture_output=True, text=True, check=True).stdout

    def test_backlog_reads_aw_tasks(self):
        run(self.dir, "new", "Fit: the curve", "-a", "jarvis", "--ac", "one", "--ac", "two",
            "-d", "desc", "--priority", "high", "--by", "g")
        run(self.dir, "new", "Child", "-p", "1", "--dep", "1", "--by", "g")
        run(self.dir, "set", "1", "-s", "In Progress", "--check-ac", "2", "--append-notes", "n",
            "--summary", "s", "--by", "g")
        out = self.bl("task", "list", "--plain")
        self.assertIn("TASK-1 - Fit: the curve (ac: 1/2)", out)
        view = self.bl("task", "view", "task-1", "--plain")
        self.assertIn("Status: ◒ In Progress", view)
        self.assertIn("TASK-1.1 - Child", view)

    def test_aw_reads_backlog_edits(self):
        run(self.dir, "new", "A", "--by", "g")
        self.bl("task", "edit", "task-1", "-s", "Done", "--comment", "from the board",
                "--comment-author", "@user", "--plain")
        self.bl("task", "create", "Made on the board", "-a", "@user", "--plain")
        out = run(self.dir, "check").stdout
        self.assertIn("status: To Do -> Done", out)
        self.assertIn("created outside aw: Made on the board", out)
        run(self.dir, "check", "--record", "--by", "grace")
        run(self.dir, "set", "2", "-s", "In Progress", "--by", "jarvis")
        self.assertEqual(run(self.dir, "check").stdout.strip(), "ok")

    def test_backlog_accepts_new_statuses_and_hides_obsolete(self):
        run(self.dir, "new", "A", "-s", "Unknown", "--by", "g")
        run(self.dir, "new", "B", "-s", "Help Needed", "--by", "g")
        run(self.dir, "new", "C", "--by", "g")
        run(self.dir, "obsolete", "3", "--reason", "dropped", "--by", "g")
        out = self.bl("task", "list", "--plain")
        self.assertIn("Unknown:", out)
        self.assertIn("Help Needed:", out)
        self.assertNotIn("TASK-3", out)


if __name__ == "__main__":
    unittest.main()


class TestUninstall(unittest.TestCase):
    """Install everything into a fake home, then remove it again."""

    def setUp(self):
        self.home = Path(tempfile.mkdtemp(prefix="aw-home-"))
        h = self.home
        (h / ".claude").mkdir()
        (h / ".claude" / "settings.json").write_text(json.dumps({
            "model": "opus", "hooks": {"Stop": [{"hooks": [{"type": "command", "command": "say done"}]}]}}))
        (h / ".config" / "opencode").mkdir(parents=True)
        (h / ".config" / "opencode" / "opencode.jsonc").write_text(
            '{\n  // mine\n  "theme": "dark",\n  "experimental": { "other": 1 }\n}\n')
        (h / ".omp" / "agent").mkdir(parents=True)
        (h / ".omp" / "agent" / "config.yml").write_text("model: x\ntodo:\n  backend: native\n")
        (h / "bin").mkdir()
        # only the fake bin folder and system folders: uninstall must never see a real aw command
        self.env = {"PATH": "%s:/usr/bin:/bin" % (h / "bin")}
        run(h, "install", "--home", str(h), env=self.env)
        self.script = h / ".agents" / "skills" / "agents-workspace" / "scripts" / "aw.py"
        self.aw(["install", "command", "--path", str(h / "bin")])
        self.aw(["hook", "claude-code", "install", "--settings", str(h / ".claude" / "settings.json"),
                 "--commands-dir", str(h / ".claude" / "commands")])
        self.aw(["hook", "opencode", "install", "--config", str(h / ".config" / "opencode" / "opencode.jsonc")])
        self.aw(["hook", "omp", "install", "--agent-dir", str(h / ".omp" / "agent")])
        (h / ".claude" / "commands" / "mine.md").write_text("my own command\n")

    def tearDown(self):
        shutil.rmtree(self.home, ignore_errors=True)

    def aw(self, argv, check=True):
        r = subprocess.run([sys.executable, str(self.script)] + argv, capture_output=True, text=True,
                           env=dict(os.environ, **self.env))
        if check and r.returncode:
            raise AssertionError(r.stdout + r.stderr)
        return r

    def test_dry_run_changes_nothing(self):
        before = {str(p): p.read_bytes() for p in self.home.rglob("*") if p.is_file()}
        r = self.aw(["uninstall", "--home", str(self.home), "--dry-run"])
        self.assertIn("would do:", r.stdout)
        self.assertIn("plugins/aw", r.stdout)
        after = {str(p): p.read_bytes() for p in self.home.rglob("*") if p.is_file()}
        self.assertEqual(before, after)

    def test_uninstall_removes_aw_and_keeps_switches_and_foreign_things(self):
        h = self.home
        r = self.aw(["uninstall", "--home", str(h)])
        self.assertFalse((h / ".agents" / "skills" / "agents-workspace").exists())
        self.assertFalse((h / ".claude" / "skills" / "agents-workspace").exists())
        self.assertFalse((h / "bin" / "aw").exists())
        self.assertFalse((h / ".claude" / "commands" / "tasks.md").exists())
        self.assertTrue((h / ".claude" / "commands" / "mine.md").exists())
        settings = json.loads((h / ".claude" / "settings.json").read_text())
        self.assertEqual(settings["model"], "opus")
        self.assertEqual(settings["hooks"], {"Stop": [{"hooks": [{"type": "command", "command": "say done"}]}]})
        self.assertEqual(settings["env"], {"CLAUDE_CODE_ENABLE_TODO_TOOLS": "1"})
        oc = h / ".config" / "opencode"
        self.assertFalse((oc / "plugins" / "aw").exists())
        self.assertFalse((oc / "commands" / "hand-off.md").exists())
        cfg = aw.jsonc_load((oc / "opencode.jsonc").read_text())
        self.assertEqual(cfg["experimental"], {"todo": True, "other": 1})
        self.assertFalse((h / ".omp" / "agent" / "extensions" / "aw").exists())
        self.assertNotIn("backend", (h / ".omp" / "agent" / "config.yml").read_text())
        self.assertIn("model: x", (h / ".omp" / "agent" / "config.yml").read_text())
        self.assertIn("Kept the task-list settings", r.stdout)
        self.assertIn("aw uninstall --claude-code --opencode", r.stdout)
        self.assertTrue(list((h / ".claude").glob("settings.json.bak-*")))

    def test_switch_flags_remove_the_task_list_settings(self):
        h = self.home
        r = self.aw(["uninstall", "--home", str(h), "--claude-code", "--opencode"])
        self.assertNotIn("Kept", r.stdout)
        settings = json.loads((h / ".claude" / "settings.json").read_text())
        self.assertNotIn("env", settings)
        text = (h / ".config" / "opencode" / "opencode.jsonc").read_text()
        self.assertEqual(aw.jsonc_load(text)["experimental"], {"other": 1})
        self.assertIn("// mine", text)

    def test_hook_uninstall_one_harness(self):
        h = self.home
        r = self.aw(["hook", "opencode", "uninstall", "--config", str(h / ".config" / "opencode" / "opencode.jsonc")])
        self.assertIn("aw hook opencode uninstall --todo-switch", r.stdout)
        self.assertFalse((h / ".config" / "opencode" / "plugins" / "aw").exists())
        self.assertTrue((h / ".omp" / "agent" / "extensions" / "aw").exists())
        r = self.aw(["hook", "opencode", "uninstall", "--todo-switch",
                     "--config", str(h / ".config" / "opencode" / "opencode.jsonc")])
        self.assertNotIn("todo", aw.jsonc_load((h / ".config" / "opencode" / "opencode.jsonc").read_text())["experimental"])
        r = self.aw(["hook", "opencode", "uninstall", "--todo-switch",
                     "--config", str(h / ".config" / "opencode" / "opencode.jsonc")])
        self.assertIn("nothing to remove", r.stdout)

    def test_inline_experimental_block_is_removed_whole(self):
        p = self.home / "oc.jsonc"
        p.write_text('{\n  "experimental": { "todo": true },\n  "theme": "x"\n}\n')
        new = aw._jsonc_remove_todo(p.read_text(), p)
        self.assertEqual(aw.jsonc_load(new), {"theme": "x"})

    def test_foreign_plugin_folder_is_left_alone(self):
        d = self.home / "plugins" / "aw"
        d.mkdir(parents=True)
        (d / "index.ts").write_text("// someone else's plugin\n")
        self.assertEqual(aw._remove_owned_dir(d, ["index.ts"]), [])

    def test_omp_nested_todo_with_other_keys(self):
        self.assertEqual(aw._yaml_remove_todo_backend("todo:\n  backend: aw\n  x: 1\nother: 2\n"),
                         "todo:\n  x: 1\nother: 2\n")
        self.assertEqual(aw._yaml_remove_todo_backend("a: 1\ntodo.backend: aw\n"), "a: 1\n")


class TestTwoMachines(Base):
    def test_conflict_copies_are_reported_and_block_writes(self):
        run(self.dir, "new", "A", "--by", "grace")
        task = self.ws.task_files()[0]
        (task.parent / (task.stem + " (mbp's conflicted copy 2026-12-13).md")).write_text(task.read_text())
        j = self.ws.journal_path()
        (j.parent / (j.stem + ".sync-conflict-20261213-101010-ABCDEFG.md")).write_text("x\n")
        (task.parent / (task.stem + " 2.md")).write_text(task.read_text())
        (self.ws.bl / "docs" / "notes 2.md").write_text("no original, so not a copy\n")
        r = run(self.dir, "check", check=False)
        self.assertEqual(r.returncode, 1)
        self.assertIn("Dropbox", r.stdout)
        self.assertIn("Syncthing", r.stdout)
        self.assertIn("iCloud", r.stdout)
        self.assertNotIn("notes 2.md", r.stdout)
        self.assertNotIn("used by", r.stdout)  # copies are not duplicates
        self.assertIn("fix the sync conflicts above first", r.stdout)
        r = run(self.dir, "set", "1", "-s", "Done", "--by", "grace", check=False)
        self.assertEqual(r.returncode, 2)
        self.assertIn("sync conflict", r.stderr)

    def test_git_markers_stop_check_early(self):
        run(self.dir, "new", "A", "--by", "grace")
        j = self.ws.journal_path()
        j.write_text(j.read_text() + "<<<<<<< HEAD\nx\n=======\ny\n>>>>>>> other\n")
        r = run(self.dir, "check", check=False)
        self.assertIn("git conflict markers in journal/", r.stdout)
        self.assertIn("fix the sync conflicts above first", r.stdout)
        ctx = aw.session_context(self.ws, "claude", "claude-code", "")
        self.assertIn("sync conflict", ctx[0])

    def test_renumber_fixes_a_duplicate_id(self):
        run(self.dir, "new", "From mac", "--by", "grace")
        run(self.dir, "new", "Other", "--by", "grace", "--dep", "1")
        run(self.dir, "set", "1", "-s", "In Progress", "--by", "grace")
        # the other machine made its own TASK-1 at another time
        dup = self.ws.bl / "tasks" / "task-1 - From-linux.md"
        dup.write_text("---\nid: TASK-1\ntitle: From linux\nstatus: To Do\nassignee: []\n"
                       "created_date: '2026-12-13T09:00:00Z'\nlabels: []\ndependencies: []\n---\n\n"
                       "## Comments\n\n<!-- COMMENTS:BEGIN -->\nauthor: @jarvis\ncreated: 2026-12-13T09:00:00Z\n\n"
                       "---\n\n[test] created\n\n---\n<!-- COMMENTS:END -->\n")
        j = self.ws.journal_path()
        j.write_text(j.read_text() + "2026-12-13T09:00:00Z | jarvis | test | TASK-1 | created: From linux\n")
        r = run(self.dir, "check", check=False)
        self.assertIn("TASK-1 is used by 2 files", r.stdout)
        self.assertIn("aw renumber TASK-1 --file", r.stdout)
        r = run(self.dir, "renumber", "TASK-1", "--file", str(dup.relative_to(self.ws.ws)), "--by", "user")
        self.assertIn("TASK-1 -> TASK-3", r.stdout)
        self.assertIn("TASK-2", r.stdout)  # depends on TASK-1: user checks which one
        self.assertFalse(dup.exists())
        _, fm, body = self.ws.get_task("3")
        self.assertEqual(fm["title"], "From linux")
        self.assertIn("renumbered from TASK-1", body)
        lines = self.journal()
        self.assertIn("2026-12-13T09:00:00Z | jarvis | test | TASK-3 | created: From linux", lines)
        self.assertEqual(sum(1 for l in lines if "| TASK-1 | created" in l), 1)
        self.assertEqual(self.ws.get_task("1")[1]["title"], "From mac")
        self.assertIn("ok", run(self.dir, "check").stdout)
        r = run(self.dir, "renumber", "TASK-1", "--file", "x.md", "--by", "user", check=False)
        self.assertIn("not used by more than one file", r.stderr)

    def test_unreadable_state_is_rebuilt(self):
        run(self.dir, "new", "A", "--by", "grace")
        run(self.dir, "round", "--by", "grace")
        (self.ws.meta / "snapshot.json").write_text("<<<<<<< HEAD\n{}\n")
        (self.ws.meta / "rounds.json").write_text("{bad")
        r = run(self.dir, "check")
        self.assertIn("snapshot.json was unreadable", r.stdout)
        self.assertIn("rounds.json was unreadable", r.stdout)
        self.assertNotIn("DIRECT EDIT", r.stdout)
        self.assertEqual(aw.read_state(self.ws.meta / "rounds.json"), {})

    def test_other_machine_note(self):
        run(self.dir, "new", "A", "--by", "grace", env={"AW_HOST": "linuxbox"})
        self.assertEqual(aw.read_state(self.ws.meta / "machine.json")["host"], "linuxbox")
        r = run(self.dir, "check", env={"AW_HOST": "mac"})
        self.assertIn("NOTE last written on linuxbox", r.stdout)
        os.environ["AW_HOST"] = "mac"
        try:
            line, ctx = aw.session_context(self.ws, "claude", "claude-code", "")
        finally:
            del os.environ["AW_HOST"]
        self.assertIn("last written on linuxbox", line)
        run(self.dir, "set", "1", "-s", "In Progress", "--by", "grace", env={"AW_HOST": "mac"})
        self.assertNotIn("last written", run(self.dir, "check", env={"AW_HOST": "mac"}).stdout)


class TestClaudeHookLog(Base):
    def test_calls_and_failures_are_logged(self):
        log = self.dir / "hooks.log"
        env = {"AW_HOOK_LOG": str(log)}
        run(self.dir, "new", "A", "--by", "grace")
        data = json.dumps({"cwd": str(self.dir), "session_id": "s"})
        subprocess.run([sys.executable, str(AW), "hook", "claude-code", "session-start"], input=data,
                       capture_output=True, text=True, env=dict(os.environ, **env))
        subprocess.run([sys.executable, str(AW), "hook", "claude-code", "pre-tool"], input="{not json",
                       capture_output=True, text=True, env=dict(os.environ, **env))
        text = log.read_text()
        self.assertIn("session-start cwd=%s who=claude aw: 1 open" % self.dir, text)
        self.assertIn("pre-tool cwd=None FAILED: Traceback", text)
        self.assertEqual(len(text.strip().splitlines()), 2)

    def test_log_is_trimmed(self):
        log = self.dir / "hooks.log"
        log.write_text(("x" * 99 + "\n") * 2100)
        saved = os.environ["AW_HOOK_LOG"]
        os.environ["AW_HOOK_LOG"] = str(log)
        try:
            aw.claude_hook_log("hello")
        finally:
            os.environ["AW_HOOK_LOG"] = saved
        self.assertLess(log.stat().st_size, 120000)
        self.assertTrue(log.read_text().rstrip().endswith("hello"))


REPO = HERE.parent


class TestRelease(unittest.TestCase):
    def test_generated_files_are_in_step(self):
        r = subprocess.run([sys.executable, str(REPO / "tools" / "release.py"), "--check"], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_skill_frontmatter_follows_the_agent_skills_spec(self):
        try:
            import yaml
        except ImportError:
            self.skipTest("needs PyYAML")
        _, head, body = (REPO / "skills" / "agents-workspace" / "SKILL.md").read_text().split("---\n", 2)
        fm = yaml.safe_load(head)
        name = fm["name"]
        self.assertRegex(name, r"^[a-z0-9]+(-[a-z0-9]+)*$")
        self.assertLessEqual(len(name), 64)
        self.assertEqual(name, "agents-workspace")  # the folder name
        self.assertTrue(0 < len(fm["description"]) <= 1024)
        self.assertTrue(0 < len(fm["compatibility"]) <= 500)
        self.assertTrue(all(isinstance(k, str) and isinstance(v, str) for k, v in fm["metadata"].items()))
        self.assertEqual(fm["metadata"]["version"], aw.AW_VERSION)
        self.assertEqual(fm["license"], "BSD-3-Clause")
        self.assertLess(len(body.splitlines()), 500)


@unittest.skipUnless(shutil.which("curl") or shutil.which("wget"), "needs curl or wget")
class TestInstallScript(unittest.TestCase):
    """install.sh against a local copy of a release (file:// URL), into a fake home."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="aw-sh-"))
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.rel = self.tmp / "release"
        (self.rel / "skills" / "agents-workspace" / "scripts").mkdir(parents=True)
        shutil.copy(AW, self.rel / "skills" / "agents-workspace" / "scripts" / "aw.py")
        shutil.copy(REPO / "SHA256SUMS", self.rel / "SHA256SUMS")
        self.bin = self.tmp / "bin"
        self.bin.mkdir()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def sh(self, *args):
        env = dict(os.environ, HOME=str(self.home), AW_BASE_URL="file://%s" % self.rel,
                   PATH="%s:%s" % (self.bin, os.environ["PATH"]))
        return subprocess.run(["sh", str(REPO / "install.sh")] + list(args), capture_output=True, text=True, env=env)

    def test_default_installs_aw_only(self):
        (self.home / ".config" / "opencode").mkdir(parents=True)
        r = self.sh()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue((self.home / ".agents" / "skills" / "agents-workspace" / "scripts" / "aw.py").exists())
        self.assertFalse((self.home / ".config" / "opencode" / "plugins").exists())
        self.assertIn("--claude-code, --opencode, --omp or --all", r.stdout)

    def test_options_connect_harnesses_and_write_the_command(self):
        (self.home / ".claude").mkdir()
        (self.home / ".omp" / "agent").mkdir(parents=True)
        r = self.sh("--all", "--command", str(self.bin))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        settings = json.loads((self.home / ".claude" / "settings.json").read_text())
        self.assertIn(".agents/skills/agents-workspace/scripts/aw.py", json.dumps(settings["hooks"]))
        self.assertTrue((self.home / ".omp" / "agent" / "extensions" / "aw" / "index.ts").exists())
        self.assertIn("aw install command", (self.bin / "aw").read_text())
        self.assertIn("connecting claude-code", r.stdout)
        self.assertNotIn("connecting opencode", r.stdout)

    def test_dry_run_changes_nothing(self):
        (self.home / ".claude").mkdir()
        r = self.sh("--claude-code", "--command", str(self.bin), "--dry-run")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        # macOS Python may cache into ~/Library; anything else written would be a change
        self.assertEqual(sorted(p.name for p in self.home.iterdir() if p.name != "Library"), [".claude"])
        self.assertEqual(list((self.home / ".claude").iterdir()), [])
        self.assertFalse((self.bin / "aw").exists())

    def test_bad_checksum_or_version_installs_nothing(self):
        p = self.rel / "skills" / "agents-workspace" / "scripts" / "aw.py"
        p.write_text(p.read_text() + "\n# changed\n")
        r = self.sh()
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("checksum mismatch", r.stderr)
        self.assertFalse((self.home / ".agents").exists())
        r = self.sh("--bogus")
        self.assertIn("unknown option", r.stderr)


class TestClaudePlugin(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp(prefix="aw-plugin-"))
        (self.home / ".claude").mkdir()
        self.settings = self.home / ".claude" / "settings.json"

    def tearDown(self):
        shutil.rmtree(self.home, ignore_errors=True)

    def hook_install(self):
        return run(self.home, "hook", "claude-code", "install", "--settings", str(self.settings),
                   "--commands-dir", str(self.home / ".claude" / "commands"))

    def test_hook_install_with_the_plugin_adds_only_the_switch_and_removes_old_hooks(self):
        self.hook_install()
        self.assertIn("hooks", json.loads(self.settings.read_text()))
        cfg = json.loads(self.settings.read_text())
        cfg["enabledPlugins"] = {"aw@aw": True}
        cfg["hooks"]["Stop"][0]["hooks"].append({"type": "command", "command": "say done"})
        self.settings.write_text(json.dumps(cfg))
        r = self.hook_install()
        self.assertIn("the aw plugin has it", r.stdout)
        cfg = json.loads(self.settings.read_text())
        self.assertEqual(cfg["hooks"], {"Stop": [{"hooks": [{"type": "command", "command": "say done"}]}]})
        self.assertEqual(cfg["env"]["CLAUDE_CODE_ENABLE_TODO_TOOLS"], "1")
        self.assertIn("nothing changed", self.hook_install().stdout)

    def test_aw_install_leaves_the_skill_to_the_plugin(self):
        run(self.home, "install", "--home", str(self.home))
        link = self.home / ".claude" / "skills" / "agents-workspace"
        self.assertTrue(link.is_symlink())
        self.settings.write_text(json.dumps({"enabledPlugins": {"aw@aw": True}}))
        r = run(self.home, "install", "--home", str(self.home))
        self.assertIn("the aw plugin brings the skill", r.stdout)
        self.assertFalse(link.exists() or link.is_symlink())

    def test_plugin_hooks_and_bin_run_from_the_plugin_root(self):
        ws = Path(tempfile.mkdtemp(prefix="aw-pws-"))
        try:
            run(ws, "init", "--by", "user")
            hooks = json.loads((REPO / "hooks" / "hooks.json").read_text())["hooks"]
            cmd = hooks["SessionStart"][0]["hooks"][0]["command"].replace("${CLAUDE_PLUGIN_ROOT}", str(REPO))
            r = subprocess.run(cmd, shell=True, input=json.dumps({"cwd": str(ws), "session_id": "s"}),
                               capture_output=True, text=True)
            self.assertIn("systemMessage", r.stdout)
            r = subprocess.run([str(REPO / "bin" / "aw"), "--version"], capture_output=True, text=True)
            self.assertIn("aw %s" % aw.AW_VERSION, r.stdout)
            self.assertIn("${CLAUDE_PLUGIN_ROOT}", (REPO / "commands" / "tasks.md").read_text())
        finally:
            shutil.rmtree(ws, ignore_errors=True)


class TestSkillsCliLayout(unittest.TestCase):
    """`npx skills add -g` may leave ~/.agents/skills/agents-workspace as a link to its own copy."""

    def test_install_updates_through_a_link(self):
        home = Path(tempfile.mkdtemp(prefix="aw-npx-"))
        try:
            real = home / "store" / "agents-workspace"
            (real / "scripts").mkdir(parents=True)
            (real / "SKILL.md").write_text("---\nname: agents-workspace\ndescription: old\n---\n")
            (real / "scripts" / "aw.py").write_text("# old\n")
            (home / ".agents" / "skills").mkdir(parents=True)
            (home / ".agents" / "skills" / "agents-workspace").symlink_to(real, target_is_directory=True)
            r = run(home, "install", "--home", str(home))
            self.assertIn("aw %s" % aw.AW_VERSION, r.stdout)
            self.assertEqual((real / "SKILL.md").read_text(), aw.SKILL_MD)
            self.assertTrue((home / ".agents" / "skills" / "agents-workspace").is_symlink())
        finally:
            shutil.rmtree(home, ignore_errors=True)


class TestListFiltersAndArchive(Base):
    def test_list_by_label_and_parent(self):
        run(self.dir, "new", "Debate", "-l", "debate", "--by", "grace")
        run(self.dir, "new", "Claim", "-p", "TASK-1", "-l", "claim", "--by", "grace")
        run(self.dir, "new", "Other", "--by", "grace")
        self.assertEqual([l.split()[0] for l in run(self.dir, "list", "--label", "debate").stdout.splitlines()],
                         ["TASK-1"])
        self.assertEqual([l.split()[0] for l in run(self.dir, "list", "--parent", "TASK-1").stdout.splitlines()],
                         ["TASK-1.1"])

    def test_archive_keeps_families_together(self):
        run(self.dir, "new", "Open parent", "--by", "grace")                      # TASK-1, stays open
        run(self.dir, "new", "Done child", "-p", "TASK-1", "--by", "grace")       # TASK-1.1, Done
        run(self.dir, "new", "Done parent", "--by", "grace")                      # TASK-2, Done
        run(self.dir, "new", "Open child", "-p", "TASK-2", "--by", "grace")       # TASK-2.1, stays open
        run(self.dir, "new", "Done family", "--by", "grace")                      # TASK-3, Done
        run(self.dir, "new", "Done child 2", "-p", "TASK-3", "--by", "grace")     # TASK-3.1, Done
        for tid in ("TASK-1.1", "TASK-2", "TASK-3", "TASK-3.1"):
            run(self.dir, "set", tid, "-s", "Done", "--summary", "done", "--by", "grace")
        out = run(self.dir, "archive", "--all", "--by", "grace").stdout
        self.assertIn("2 Done tasks kept", out)                                    # TASK-1.1 and TASK-2
        listed = [l.split()[0] for l in run(self.dir, "list").stdout.splitlines()]
        self.assertEqual(listed, ["TASK-1", "TASK-1.1", "TASK-2", "TASK-2.1"])
        archived = sorted(p.name.split(" ")[0] for p in (self.ws.bl / "archive" / "tasks").glob("*.md"))
        self.assertEqual(archived, ["task-3", "task-3.1"])

    def test_archive_done_and_old_only(self):
        for title in ("Old", "Recent", "Open"):
            run(self.dir, "new", title, "--by", "grace")
        for tid in ("TASK-1", "TASK-2"):
            run(self.dir, "set", tid, "-s", "Done", "--summary", "done", "--by", "grace")
        path = next((self.ws.bl / "tasks").glob("task-1 *.md"))
        path.write_text(re.sub(r"(?m)^updated_date: .*$", "updated_date: '2026-01-01T00:00:00Z'", path.read_text()))
        run(self.dir, "round", "--by", "grace")  # the hand edit above is recorded, as aw would see it
        self.assertIn("would archive TASK-1", run(self.dir, "archive", "--dry-run", "--by", "grace").stdout)
        self.assertTrue(path.exists())
        run(self.dir, "archive", "--by", "grace")
        self.assertFalse(path.exists())
        self.assertTrue(next((self.ws.bl / "archive" / "tasks").glob("task-1 *.md")).exists())
        self.assertEqual([l.split()[0] for l in run(self.dir, "list").stdout.splitlines()], ["TASK-2", "TASK-3"])
        self.assertIn("archived (Done", self.journal()[-1])
        self.assertIn("would archive TASK-2", run(self.dir, "archive", "--all", "--dry-run", "--by", "grace").stdout)
        self.assertNotIn("TASK-3", run(self.dir, "archive", "--all", "--dry-run", "--by", "grace").stdout)


class TestTextFromFiles(Base):
    def test_comment_and_description_from_files(self):
        text = "Act I.\n**Where**: `z_peak` and $HOME stay as written\nline three"
        f = self.dir / "turn.md"
        f.write_text(text + "\n")
        run(self.dir, "new", "Debate", "--description-file", str(f), "--by", "grace")
        run(self.dir, "comment", "TASK-1", "--file", str(f), "--by", "grace")
        shown = run(self.dir, "show", "TASK-1").stdout
        self.assertEqual(shown.count("`z_peak` and $HOME stay as written"), 2)
        self.assertIn("line three", shown)
        f.write_text("New description\n")
        run(self.dir, "set", "TASK-1", "--description-file", str(f), "--by", "grace")
        self.assertIn("New description", run(self.dir, "show", "TASK-1").stdout)

    def test_text_and_file_together_or_neither_refused(self):
        run(self.dir, "new", "T", "--by", "grace")
        f = self.dir / "c.md"
        f.write_text("x")
        r = run(self.dir, "comment", "TASK-1", "inline", "--file", str(f), "--by", "grace", check=False)
        self.assertIn("not both", r.stderr)
        r = run(self.dir, "comment", "TASK-1", "--by", "grace", check=False)
        self.assertIn("no comment text", r.stderr)
        r = run(self.dir, "set", "TASK-1", "-d", "a", "--description-file", str(f), "--by", "grace", check=False)
        self.assertIn("not both", r.stderr)
        r = run(self.dir, "comment", "TASK-1", "--file", str(self.dir / "missing.md"), "--by", "grace", check=False)
        self.assertIn("cannot read", r.stderr)


class TestDocs(Base):
    def test_doc_from_file_then_revised(self):
        draft = self.dir / "draft.md"
        draft.write_text("# Design\n\nFirst version.\n")
        r = run(self.dir, "doc", "Design: fit pipeline", "--file", str(draft), "--by", "leonardo")
        self.assertEqual(r.stdout.strip(), "doc-1")
        path = next((self.ws.bl / "docs").glob("doc-1 - *.md"))
        self.assertIn("First version.", path.read_text())
        draft.write_text("# Design\n\nSecond version.\n")
        run(self.dir, "doc", "doc-1", "--file", str(draft), "-m", "after review", "--by", "leonardo")
        text = path.read_text()
        self.assertIn("Second version.", text)
        self.assertNotIn("First version.", text)
        self.assertIn("updated_date:", text)
        self.assertIn("| leonardo | test | doc-1 | updated doc Design: fit pipeline (text). after review", self.journal()[-1])
        run(self.dir, "doc", "doc-1", "--title", "Design: fitting", "--text", "Third.", "--by", "leonardo")
        self.assertTrue(next((self.ws.bl / "docs").glob("doc-1 - Design-fitting*.md")).exists())
        self.assertEqual(len(list((self.ws.bl / "docs").glob("doc-1 *.md"))), 1)
        r = run(self.dir, "doc", "doc-9", "--text", "x", "--by", "leonardo", check=False)
        self.assertIn("no doc with id doc-9", r.stderr)
        r = run(self.dir, "doc", "doc-1", "--by", "leonardo", check=False)
        self.assertIn("say what changes", r.stderr)

    def test_decision_update_sections_and_status(self):
        run(self.dir, "decision", "Use Mermaid", "--text", "Mermaid by default", "--by", "user")
        run(self.dir, "decision", "decision-1", "--status", "accepted", "--consequences", "SVG when needed",
            "-m", "agreed", "--by", "user")
        path = next((self.ws.bl / "decisions").glob("decision-1 - *.md"))
        text = path.read_text()
        self.assertIn("status: accepted", text)
        self.assertIn("Mermaid by default", text)
        self.assertIn("SVG when needed", text)
        self.assertIn("updated decision Use Mermaid (consequences, status: proposed -> accepted). agreed",
                      self.journal()[-1])
        self.assertIn("ok", run(self.dir, "check").stdout)
