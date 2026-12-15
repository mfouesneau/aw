---
name: agents-workspace
description: >-
  Private project record in .agents-workspace/: tasks, docs, decisions and an append-only journal,
  written only through the aw script. Use at the start of any multi-step or multi-session work in a
  project, whenever you create, claim, update or finish a task, when the user changes a task, and
  when resuming work on another machine or in another harness.
license: BSD-3-Clause
compatibility: Needs Python 3.8 or newer (standard library only), on macOS or Linux.
metadata:
  version: "1.6.1"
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
