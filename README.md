# aw: a shared, traceable task record for AI agents and you

Version 1.6.1 (`aw --version`). See [Versions](#versions).

`aw` keeps a project's agent work (tasks, decisions, notes and a journal of every change) in one private
folder, `.agents-workspace/`, and makes every coding harness you use read and write it the same way.

## The problem

When several AI agents (and you) work on the same project across sessions, harnesses and machines:

- **The state is scattered.** Each harness keeps its own to-do list, and it vanishes when the session ends.
  Plans live in hand-edited Markdown that drifts: headers still say "awaiting approval", checkboxes are never
  ticked after the work is done, the same decision is copied into three files.
- **Nobody can tell who did what.** Summaries are rewritten by hand; there is no record of which agent, in
  which harness, changed which task, or why.
- **Agents overwrite each other.** Two agents editing one shared plan file lose each other's changes.
- **"Done" means nothing.** An agent ticks its own checklist and moves on; nothing checks that the acceptance
  criteria were met or that a summary was written.
- **Resuming is guesswork.** On another machine, or in another harness, the next session starts from scratch
  because the real state was in a chat that is gone.

## What aw does about it

```mermaid
flowchart LR
    CC["Claude Code<br/>(hooks)"] --> AW
    OC["opencode / OpenChamber<br/>(plugin)"] --> AW
    OMP["oh-my-pi<br/>(extension)"] --> AW
    YOU["you<br/>(aw, /tasks, Backlog board)"] --> AW
    AW["aw<br/>one writer, file lock"] --> T["task file<br/>(Backlog.md format)"]
    AW --> C["comment on the task<br/>[harness] change"]
    AW --> J["journal line<br/>time | who | harness | task | change"]
```

- **One record, in the project.** `.agents-workspace/` holds the tasks (one file each, in Backlog.md's format),
  docs, decisions and an append-only journal. Copy the folder and the state moves with it. It is private: keep
  it out of git (commit it by hand only if you choose to).
- **One writer.** Every change goes through `aw`, which writes the task file, a comment on the task and a
  journal line together, under a lock. Direct edits (for example in the Backlog.md board) are noticed and
  recorded at the next `aw round`.
- **Every change is named.** Each line says when, who (agent or `user`), which harness, which task, what.
- **"Done" is checked.** In the supported harnesses an agent cannot tick off a task in its list until aw
  records it as Done, which needs the acceptance criteria ticked and a summary written.
- **Your inbox.** Tasks that wait on you (status Unknown or Help Needed) are assigned to `@user` automatically
  and shown first on the board.
- **Harness lists stay views.** Each harness shows only the tasks its session works on; the full board is one
  command away (`/tasks`).

## Contents

```
skills/agents-workspace/
  SKILL.md          the rules agents follow (Agent Skills format; generated from aw.py)
  scripts/aw.py     the aw script: Python 3.8+, standard library only (uses PyYAML if present)
install.sh          the quick installer (curl … | sh)
.claude-plugin/     the Claude Code plugin and its marketplace entry; with hooks/, commands/, bin/
SHA256SUMS          checksums install.sh verifies
tools/release.py    regenerates everything above from aw.py
tests/test_aw.py    108 tests, including Backlog.md compatibility and every harness bridge
```

`aw.py` is self-contained: it carries the skill text, the harness hooks, the opencode plugin and the oh-my-pi
extension. Copy that one file and you have everything.

## Install

Pick one way:

| Way | Command | Gives you |
|---|---|---|
| Quick installer | `curl -fsSL https://raw.githubusercontent.com/mfouesneau/aw/main/install.sh \| sh` | aw for your user; options connect harnesses and add the `aw` command |
| Claude Code plugin | `/plugin marketplace add mfouesneau/aw`, then `/plugin install aw@aw` | Claude Code only: skill, hooks and commands in one, nothing edited |
| Agent Skills tools | `npx skills add mfouesneau/aw -g` | the skill in the agents' shared folder; then connect harnesses with aw |
| From a copy | `python3 path/to/aw.py install` | the same as the quick installer, from a file you have |

### Quick installer

```bash
curl -fsSL https://raw.githubusercontent.com/mfouesneau/aw/main/install.sh | sh
curl -fsSL https://raw.githubusercontent.com/mfouesneau/aw/main/install.sh | sh -s -- --all --command ~/.local/bin
```

| Option | Does |
|---|---|
| (none) | Installs aw for your user (`aw install`, below) and lists the harnesses it found |
| `--claude-code` `--opencode` `--omp` | Also connects that harness (`aw hook <harness> install`) |
| `--all` | Connects every one of those found on this machine |
| `--command DIR` | Also writes the `aw` command into DIR |
| `--version X` | Installs release X instead of the one the script names |
| `--dry-run` | Shows what would be done, changes nothing |

It needs python3 3.8+ and curl or wget. It downloads `aw.py` from the release tag (`v1.4.0`), checks it against
`SHA256SUMS`, then runs aw's own installers, so everything below applies. To read it first:
`curl -fsSL …/install.sh -o install.sh; less install.sh; sh install.sh`.

### Claude Code plugin

```
/plugin marketplace add mfouesneau/aw
/plugin install aw@aw
```

The plugin carries the skill, the four hooks and the commands, which are named `/aw:tasks` and `/aw:hand-off`.
It changes no settings file. While it is enabled, `aw` is a command for Claude itself (the plugin's `bin/` is on
the PATH of Claude Code's shell), but not in your own terminal: for that, use the quick installer with
`--command`, or `aw install command`.

Claude Code's task list needs one setting a plugin cannot set. Add it with the quick installer's
`--claude-code`, or with `aw hook claude-code install`: when the plugin is enabled, these only add
`CLAUDE_CODE_ENABLE_TODO_TOOLS` and remove aw hooks an earlier install put in `settings.json`, so no hook
runs twice. `aw install` likewise leaves the skill to the plugin and drops its own Claude Code link.

### Agent Skills tools

aw follows the open [Agent Skills](https://agentskills.io/specification) format, so tools that install skills
from a repository work too, for example `npx skills add mfouesneau/aw -g`. They install the skill folder only.
Then run its installer once, to set up the Claude Code link and connect harnesses:

```bash
python3 ~/.agents/skills/agents-workspace/scripts/aw.py install
```

If the tool left `~/.agents/skills/agents-workspace` as a link to its own copy, aw updates that copy.

### From a copy: what `aw install` does

`aw install` sets aw up for your user account. Run it once from wherever you have `aw.py`:

```bash
python3 path/to/aw.py install
```

```mermaid
flowchart LR
    REAL["~/.agents/skills/agents-workspace/<br/>SKILL.md + scripts/aw.py<br/>(the one real copy)"]
    BIN["DIR/aw<br/>(the command, where you choose)"] -->|runs| REAL
    CC["~/.claude/skills/agents-workspace"] -->|"link, only if Claude Code is installed"| REAL
    OC["opencode"] -.->|reads it directly| REAL
    OMP["oh-my-pi"] -.->|reads it directly| REAL
    H["Hermes"] -.->|"skills.external_dirs"| REAL
```

It:

1. copies aw into `~/.agents/skills/agents-workspace`, the skills folder shared by opencode, oh-my-pi, Codex and
   others (Hermes reads it once you add it to `skills.external_dirs`);
2. only if Claude Code is installed (`~/.claude` exists), links `~/.claude/skills/agents-workspace` to the same
   folder, because Claude Code reads only its own skills folder. An older aw copy found there is moved to
   `~/.agents/backup/`, never deleted; a folder that is not aw's is never touched;
3. lists the harnesses it found and the command that connects each one.

`--dry-run` shows what it would do. Running it again changes nothing.

It does not create a command. To get `aw` as a command, pick a folder that is on your PATH:

```bash
python3 ~/.agents/skills/agents-workspace/scripts/aw.py install command --path ~/.local/bin
```

This writes a two-line script `DIR/aw` that runs `python3 …/aw.py` with all its arguments. It never overwrites an
`aw` it did not write, and tells you if the folder is not on your PATH. Running it again updates the path inside.

Then connect the harnesses you use (each makes a backup first, only adds what is missing, and is safe to re-run):

```bash
aw hook claude-code install
aw hook opencode install
aw hook omp install
```

Every integration calls the copy in `~/.agents`, so **to update aw**: `python3 path/to/new/aw.py install`, then
re-run the `aw hook ... install` commands (they re-point anything that still names another copy).

### Uninstall

```bash
aw uninstall --dry-run      # see what would go
aw uninstall                # remove it
```

`aw uninstall` removes everything aw installed for your user: the hooks and commands in each harness, the opencode
plugin, the omp extension and its `todo.backend: aw`, the `aw` command (found on your PATH, or give `--path DIR`),
the Claude Code link and the copy in `~/.agents/skills`. It only removes files aw wrote and settings that point at
an `aw.py`, and backs up every config file it edits. Your project workspaces (`.agents-workspace/`) are not touched.

The harnesses' own task-list switches are kept, because the task lists work without aw: Claude Code's
`CLAUDE_CODE_ENABLE_TODO_TOOLS` and opencode's `experimental.todo`. To remove them too, add the harness:

```bash
aw uninstall --claude-code --opencode
```

To disconnect one harness only: `aw hook <harness> uninstall` (add `--todo-switch` for its task-list switch).

## Quick start in a project

```bash
cd my-project
aw init --by user
aw new "Fit the photometric model" --ac "converges on the test set" -a jarvis --by user
aw board
```

---

## Using it day to day

You mostly talk to the agents as usual. aw shows up in four places:

| Where | What you see |
|---|---|
| Session start | One line: `aw: 29 open · 1 in progress · 15 waiting on you` (or a warning, see [Formats](#formats-and-migration)) |
| `/tasks` in any supported harness | The board: your inbox first, then each open status; Done counted |
| `/tasks browser` | Backlog.md's web board in your browser (this machine only); `/tasks stop` ends it |
| `/hand-off` | Before you close a session: the agent leaves a note on every task it touched (done, next step, blockers) |
| The journal | `aw journal --tail 20`: who changed what, where, when |

Common things you do yourself:

```bash
aw list --owner user                                  # your inbox
aw set TASK-12 -s "To Do" --by user -m "decided: keep" # answer a task that waited on you
aw set TASK-12 -s Done --summary "checked by hand" --by user
aw obsolete TASK-7 --reason "superseded by TASK-12" --by user
aw comment TASK-3 "use the 2025 catalogue" --by user
```

When you ask an agent to change a task, it records the change with `--by user`, so it counts as yours.

---

## Harnesses

| | Claude Code | opencode / OpenChamber | oh-my-pi (omp) | Hermes, others |
|---|---|---|---|---|
| Install | the plugin, or `aw hook claude-code install` | `aw hook opencode install` | `aw hook omp install` | skill only |
| Agent gets the summary at start | ✓ (hook) | ✓ (plugin) | ✓ (extension) | agent runs `aw round` |
| Visible line | ✓ | ✓ toast (terminal UI only) | ✓ footer | — |
| Item started → aw In Progress | ✓ | ✓ | ✓ | by hand |
| Item completed → refused until aw Done | ✓ | ✓ | ✓ | by hand |
| Your own list edits written back | ask the agent | ask the agent | ✓ automatic (`/todo`) | ask the agent |
| `/tasks`, `/tasks browser` | ✓ | ✓ | ✓ (no model call) | `aw board` |
| `/hand-off` | ✓ | ✓ | ✓ | ask the agent to hand off |
| Agent named in the journal | `claude` (or `AW_AGENT`) | agent name (`build`, `jarvis`…) | `omp` (or `AW_AGENT`) | `--by <name>` |

In every harness, a list item belongs to an aw task when its text starts with the task ID:
`TASK-12 Fit the curve`. Items without an ID are private steps and never reach aw.

### Claude Code

**Install:** the [plugin](#claude-code-plugin), or `aw hook claude-code install` (add `--dry-run` to see the
changes first). Without the plugin, it adds to
`~/.claude/settings.json`, after a backup:

- four hooks, all calling the installed `aw.py`: SessionStart, PreToolUse on `TaskUpdate`, PostToolUse on
  `TaskCreate|TaskUpdate`, Stop;
- `"env": {"CLAUDE_CODE_ENABLE_TODO_TOOLS": "1"}`, which turns Claude Code's task list on for models where it
  is off by default;
- the `/tasks` and `/hand-off` commands in `~/.claude/commands/`.

Your existing settings and hooks are kept; running it again changes nothing.

**What happens:**

- Session start: aw runs a round, the agent receives the summary (open tasks, what is in progress, changes
  since its last round, the list rules) and you see the one-line status.
- The agent adds `TASK-12 …` to its task list and starts it → aw sets TASK-12 In Progress.
- The agent marks it completed while aw does not say Done → the update is refused with the exact aw commands
  to run first.
- Stop: a warning if task files were edited outside aw.

**Check it works:** in a project with a workspace, ask "what did the session start tell you about the agents
workspace?"; it should quote the counts. `/hooks` lists the four hooks.

To name the main agent in the journal, start Claude Code with `AW_AGENT=jarvis claude`. Subagents are named
automatically: when a subagent changes its task list, Claude Code tells the hook its name (`agent_type`), and the
journal records that name, for example `robert` for a `robert` subagent or `Explore` for the built-in one.

**Log:** every hook call adds one line to `~/.claude/aw-hooks.log` (event, folder, task, result), and a failing
hook writes its full error there. Claude Code shows nothing when a hook fails, so look here first. The file is
kept under 200 kB.

### opencode and OpenChamber

**Install:** `aw hook opencode install`. In the folder of `~/.config/opencode/opencode.jsonc` it:

- writes the plugin to `plugins/aw/` (opencode finds it there by itself, `opencode plugin list` shows
  `agents-workspace`);
- adds `"experimental": { "todo": true }`, without which opencode V2 has no todo list;
- writes `/tasks` and `/hand-off` to `commands/`.

The config is edited as text, so comments and formatting are kept; a backup is made first. An unrelated
`tasks.md` command is never overwritten. OpenChamber uses the same opencode server and config.

**What happens:** the same rules as Claude Code. The agent's name (`build`, `grace`, `jarvis`…) comes from
opencode. In the terminal UI a toast shows the status line; OpenChamber shows the session's todos in its Tasks
section instead (no toast there).

**Logs:** `~/.config/opencode/plugins/aw/aw-plugin.log` records what the plugin saw and any aw error.

### oh-my-pi (omp)

Needs omp 19.2 or later (todo backends). **Install:** `aw hook omp install`. In `~/.omp/agent` it:

- writes the extension to `extensions/aw/`;
- sets `todo.backend: aw` in `config.yml`, after a backup. If another todo backend is already set, it stops and
  changes nothing.

omp finds the skill in `~/.agents/skills` by itself.

**What happens:**

- The footer shows the status line; the first prompt of a session carries the summary.
- omp tells aw about every committed todo change, so **your own `/todo` edits are recorded for you**:

  | You type | aw records |
  |---|---|
  | `/todo append TASK-12 Fit the curve` | nothing yet (the task is just in the list) |
  | `/todo start TASK-12` | TASK-12 In Progress, by user |
  | `/todo done TASK-12` | TASK-12 Done, by user, with a summary saying so |
  | `/todo drop TASK-12` | a comment "dropped from the omp todo list by the user" |

- An agent marking a TASK todo done is refused until aw says Done.
- `/tasks` prints the board straight into the transcript without asking the model; `/hand-off` is registered by
  the extension.

Notes: `/todo append TASK-12 text` makes `TASK-12` the *phase* name; aw reads the ID from the task text or, if
it has none, from its phase. A bare `/todo done` completes **every** task in the list; name the task.

**Logs:** `~/.omp/agent/extensions/aw/aw-plugin.log`.

### Hermes and other harnesses

Not connected yet (no hook system found for Hermes). Make Hermes read the shared skills folder by adding it to
`~/.hermes/config.yaml` (`aw install` prints this when it finds `~/.hermes`):

```yaml
skills:
  external_dirs:
    - ~/.agents/skills
```

Agents then follow the written procedure: start with
`aw round --by <name> --harness hermes`, record every change with aw, and finish tasks in aw before ticking
their own list.

---

### Handing off a session

Harness sessions end; the next one may be another agent, harness or machine. The journal says *what changed*,
not *where an agent stopped*. `/hand-off` closes that gap: aw lists the tasks the session touched (since the
agent's round at session start) plus the tasks in progress assigned to it, and the agent then, for each one:

- finished → ticks the criteria, writes the summary, sets Done;
- not finished → keeps it In Progress and assigned, and adds a note:
  `Hand-off 2026-12-13 (jarvis, opencode): done: …; next: …; blocked by: …; files/commits: …`;
- waiting on you → Help Needed, with the question in the note.

It ends with `aw check` and a short summary for you. The notes live in the tasks, so they travel with the
folder. It cannot run by itself when a session closes (a hook can run aw but cannot make the agent write), so
use it before you quit.

---

## Command reference

Every command that changes something needs a name: `--by <agent>` or `--by user` (or the `AW_AGENT`
environment variable). `--harness` (or `AW_HARNESS`) is recorded with it. Task IDs can be written `TASK-12`,
`task-12` or `12`.

### Set up

| Command | Does |
|---|---|
| `aw init --by user` | Create `.agents-workspace/` here. Refuses on top of an old (format 1) workspace. Options: `--name`, `--statuses` |
| `aw install [--dry-run]` | Install aw for your user: `~/.agents/skills` and the Claude Code link (see [Install](#install)) |
| `aw install command --path DIR` | Write the `aw` command into DIR (a folder on your PATH) |
| `aw skill [--install DIR] [--force]` | Print the skill, or copy it into one more skills folder |
| `aw hook claude-code install [--dry-run]` | Connect Claude Code (see above). `settings` prints the block instead |
| `aw hook opencode install [--dry-run] [--config FILE]` | Connect opencode / OpenChamber |
| `aw hook omp install [--dry-run] [--agent-dir DIR]` | Connect oh-my-pi |
| `aw uninstall [--dry-run] [--claude-code] [--opencode] [--path DIR]` | Remove everything aw installed (see [Uninstall](#uninstall)) |
| `aw hook <harness> uninstall [--dry-run] [--todo-switch]` | Disconnect one harness |

### Tasks

| Command | Does |
|---|---|
| `aw new "Title" [-a who] [-s status] [--ac "criterion"]… [-d text] [-p parent] [--dep TASK-3] [--priority high] [-l labels]` | Create a task; prints its ID. `-p` makes a subtask (`TASK-12.1`) |
| `aw set TASK [-s status] [-a who] [-t title] [--check-ac N] [--add-ac text] [--summary text] [--append-notes text] [--plan text] [-d text] [--dep …] [--add-label …] [-m why]` | Change a task. `-m` explains why, in the comment and journal |
| `aw comment TASK 'text'` / `aw comment TASK --file <path>` | Add a comment (single quotes keep Markdown and `$` as written) |
| `aw list --label <l>` / `aw list --parent TASK` | Tasks with a label / the subtasks of a task |
| `aw archive [--older-than DAYS] [--all] [--dry-run]` | Move Done tasks off the board (default: unchanged for 30 days) |
| `aw obsolete TASK --reason "why"` | Drop a task: keeps it, its history and the reason, moves it to the archive |

To finish a task properly: `aw set TASK-12 --check-ac 1 --check-ac 2 --summary "what was done, commits, files" -s Done --by jarvis`.

### Read

| Command | Does |
|---|---|
| `aw board [--done]` | The board as Markdown: summary line, your inbox, each open status |
| `aw board browser` / `aw board stop` | Start / stop Backlog.md's web board (needs `npm i -g backlog.md`) |
| `aw list [--open] [--status S] [--owner who] [--json]` | One line per task |
| `aw show TASK` | The task file with its comments |
| `aw journal [--task TASK] [--tail N]` | Journal lines |
| `aw handoff [--by NAME] [--harness H]` | What this session touched, plus the hand-off steps (what `/hand-off` runs) |

### Rounds and checks

| Command | Does |
|---|---|
| `aw round --by NAME` | Record direct edits, then show every journal line since NAME's last round. Agents start each session (and each orchestration round) with it |
| `aw check [--record --by NAME]` | Validate the files and the format; look for sync conflicts; list direct edits (`--record` writes them to the journal) |
| `aw renumber TASK --file FILE --by NAME` | Give one of two files that share an ID a new ID (see [Two machines](#two-machines)) |

### Docs and decisions

| Command | Does |
|---|---|
| `aw doc "Title" [--text "..." \| --file draft.md]` | A document in `backlog/docs/`; prints its id (`doc-3`) |
| `aw doc doc-3 (--text "..." \| --file draft.md) [--title "New title"] [-m why]` | Replace a document's text (and title); one journal line |
| `aw decision "Title" --text "decision" [--context …] [--consequences …] [--status accepted]` | A decision record in `backlog/decisions/`; `--file` takes the whole text from a file |
| `aw decision decision-2 [--status accepted] [--text …] [--context …] [--consequences …] [-m why]` | Update a decision: its status or any section |

Designs and plans are docs. Agents write a draft in their own folder (`.agents-workspace/agents/<name>/`), then
register it with `aw doc … --file`, and revise it the same way, so every version has a journal line.

### Other

| Command | Does |
|---|---|
| `aw --version` | aw's version, the workspace format and the Backlog.md format it writes |
| `aw backlog <args>` | Run Backlog.md from the right folder, arguments passed through (`aw backlog task list --plain`) |
| `aw migrate PROJECT --preview DIR` | Dry run of converting an old workspace into DIR, with a `MIGRATION.md` report |
| `aw migrate PROJECT --apply` | Convert in place (see below) |
| `aw hook <harness> <event>` | Called by the harness integrations; not for direct use |

---

## Concepts

### The workspace

```
.agents-workspace/
  WORKSPACE.md      format number (aw_format) and how to resume
  backlog/          Backlog.md 1.57.4 format: config.yml, tasks/, docs/, decisions/, drafts/, archive/
  journal/          YYYY-MM.md, one line per change: time | who | harness | item | change
  agents/<id>/      scratch notes per agent (never needed to resume)
  workflows/ claims/  team writing runs and fact-check lists
  legacy-v1/        unchanged copies of pre-migration files (after a migration)
  .aw/              aw's own state: snapshot for direct-edit detection, round marks, logs
```

### Statuses and your inbox

`Unknown`, `To Do`, `In Progress`, `Blocked`, `Help Needed`, `Done` (the only final one). New tasks start at
To Do. **Unknown** means the state was never recorded (typically after a migration) and only you can decide;
**Help Needed** means an agent waits on you; **Blocked** means waiting on another task or something outside.

```mermaid
stateDiagram-v2
    direction LR
    [*] --> Work: To Do / In Progress
    Work --> HelpNeeded: agent stuck
    Unknown --> Work: you decide
    HelpNeeded --> Work: you answer
    Work --> Done: criteria + summary
    note right of HelpNeeded: aw adds @user first + label needs-user
    note left of Unknown: same
```

When a task enters Unknown or Help Needed, aw puts `@user` first among its assignees and adds the label
`needs-user`; when it moves on, aw removes both (only if aw added them). `aw list --owner user` and the top of
`/tasks` are your inbox. Dropping a task is not a status: `aw obsolete` with a reason.

### Direct edits and rounds

Editing a task file by hand, or in the Backlog.md board, is allowed. aw keeps a snapshot; `aw round` and
`aw check --record` notice the difference and write it to the journal as `external`, with who noticed it. Each
agent's `aw round` shows only what changed since its own previous round.

### Two machines

The workspace is private, so it moves between machines by copying, a sync tool (Dropbox, iCloud, Syncthing) or a
git commit of your own. The lock only protects one machine, so two machines working at the same time can leave
conflicts. `aw check` finds them, says how to fix each, and aw refuses to write until they are fixed:

| Found | Comes from | Fix |
|---|---|---|
| A conflict copy (`… (conflicted copy …).md`, `….sync-conflict-….md`, `task-3 - x 2.md`, `….orig`) | the sync tool kept both versions | compare with the original, keep what is right there, delete the copy |
| Git conflict markers (`<<<<<<<`) in a task or the journal | a merge | keep both sides' lines, delete the marker lines |
| One ID on two files (`TASK-73` made on both machines) | both machines created the next task | `aw renumber TASK-73 --file <one of them> --by user` |

`aw renumber` gives that file the next free ID, moves its earlier journal lines to the new ID (it knows them by
their times, which match the file's comments), and lists tasks that depend on the old ID so you can check which
one they mean.

aw's own state in `.aw/` (the snapshot, rounds, task-list links) is rebuilt when a conflict has made it
unreadable. Direct edits made before that point are then no longer reported.

aw also records which machine wrote last (`.aw/machine.json`, the short host name; set `AW_HOST` to name a
machine yourself). When it was another machine, the session starts with "last written on *host* at *time*;
check this is the latest copy", and `aw check` says the same. This tells you whose copy you are working on and
that another machine was active recently. aw cannot tell that a copy is out of date when the newer one never
reached this machine, so copy the folder back before you switch.

Safe habits: work on one machine at a time; run `/hand-off` before you switch; copy or sync, then start the
next session.

### Formats and migration

`WORKSPACE.md` starts with `aw_format: 2`. Every aw command checks it and refuses to write when it does not
match, so an old or newer workspace is never damaged:

| Found | aw says | Do |
|---|---|---|
| Old workspace (format 1: `project-plan.md`, `task-plan.md`, no `backlog/`) | "older agents workspace (format 1)" | `aw migrate` |
| Newer format than this aw | "update aw on this machine" | install a newer aw |
| No format number | how to add it | add the three header lines |

The same warning appears as the session-start line in each harness. For a newer or unmarked workspace,
reading (`list`, `show`, `board`) still works; an old one has nothing aw can read until it is migrated.

**Migrating** an old workspace:

1. `aw migrate PROJECT --preview /tmp/preview` builds the new workspace in `/tmp/preview` and a `MIGRATION.md`
   report: counts, a "Needs you" list (tasks with no recorded status, conflicts between old files), the status
   mapping used, where every file went. The project is not touched.
2. `aw migrate PROJECT --apply` does it in place: every original is copied to `legacy-v1/`, the new layout is
   built, and only when every copy matches byte for byte and `aw check` passes are the originals inside
   `.agents-workspace/` removed. Files outside it (`.superpowers/`) are copied, not moved. If any check fails,
   nothing is removed.

Tasks whose state the old files did not record become Unknown, so they land in your inbox.

---

## Troubleshooting

| Symptom | Likely cause | Look at |
|---|---|---|
| No status line, agent knows nothing about the workspace | integration not installed, or the session started before installing | re-run `aw hook <harness> install`, restart the harness |
| Claude Code: nothing visible | the summary goes to the agent, not the screen | ask the agent; `/hooks` |
| opencode: plugin listed but no summary | an old `aw.py`, or an error inside | `plugins/aw/aw-plugin.log`; `aw install` the new copy, re-run `aw hook opencode install` |
| `aw: command not found` | no command installed, or its folder is not on your PATH | `aw install command --path DIR`; the line it printed |
| omp: `/todo` edits not recorded | the item has no `TASK-…` ID in its text or phase; or `todo.backend` is not `aw` | `extensions/aw/aw-plugin.log` (one `replace` line per change); omp Settings → Tools → Todos |
| "No task or phase matched" in omp | the task is not in the session's todo list yet | `/todo append TASK-12 text` first |
| A write is refused with a format message | old, newer or unmarked workspace | see [Formats](#formats-and-migration) |
| `/tasks browser` fails | Backlog.md not installed, or port in use | `npm i -g backlog.md`; `.agents-workspace/.aw/browser.log` |
| Claude Code: a hook seems to do nothing | an error inside the hook (Claude Code hides it) | `~/.claude/aw-hooks.log` |
| "the workspace has N sync conflict(s)" | the folder was copied or synced while two machines worked | `aw check`, then see [Two machines](#two-machines) |

---

## Versions

aw follows semantic versioning: the **major** number changes when a command or the workspace format changes
incompatibly, the **minor** number for new features, the **patch** number for fixes. The workspace format
(`aw_format` in `WORKSPACE.md`) is separate and only changes when old workspaces need a migration.

Everything aw installs (the opencode plugin, the omp extension, the `/tasks` and `/hand-off` commands, the `aw`
command) records the version that wrote it, so re-running an installer says `updated from 1.0.0 to 1.1.0`.

### 1.6.1 (2026-12-15)

- `aw archive` moves a family together: a task goes only with its parent and its subtasks, once every one of them
  still on the board is Done and old enough. A Done subtask of an open task (a review's checked claim, say) stays
  beside its parent; the run says how many Done tasks it kept back.

### 1.6.0 (2026-12-15)

- `aw archive`: moves Done tasks off the board into Backlog.md's archive, by default those unchanged for 30 days
  (`--older-than DAYS`, `--all`, `--dry-run`); a journal line each, history kept.
- `aw list --label <label>` and `--parent <task>` (its subtasks): agents no longer need `jq` for these.
- opencode plugin: shell commands get `AW_HARNESS=opencode`, so aw records the harness even when an agent leaves out
  `--harness` (the journal said `unknown`).
- `tools/release.py --tag`: tags the release only on a clean, committed tree with up-to-date generated files, a
  changelog section and passing tests; never commits or pushes.
- Tests no longer depend on the machine: a board already running on the default port, an `aw` command on the
  PATH, or macOS Python's caches in the home folder made three of them fail.

### 1.5.0 (2026-12-14)

- `aw comment <task> --file <path>`, and `--description-file <path>` for `aw new` and `aw set`: long or Markdown
  text read from a file, with no shell quoting. In opencode a comment with a code span in double quotes was denied
  (the shell treats backticks as a command).
- Skill: text for aw goes in single quotes, or in a file for long text.

### 1.4.0 (2026-12-14)

- `aw doc` and `aw decision` update an existing doc or decision when given its id (`aw doc doc-3 --file draft.md
  -m why`), and take their text from a file with `--file`.
- Skill: designs, plans and decisions are workspace docs (new rule 8); diagrams may go beyond Mermaid (SVG,
  Graphviz, TikZ) and use the `diagrams` skill when installed; the hand-edit fallback covers docs and decisions.

### 1.3.1 (2026-12-14)

- Skill rule 1: when aw cannot run at all, an agent may edit a task file directly, tells the user, and the
  next `aw round` records it as a direct edit.

### 1.3.0 (2026-12-14)

- Quick installer: `curl … install.sh | sh`, with `--claude-code`, `--opencode`, `--omp`, `--all`, `--command DIR`,
  `--version`, `--dry-run`; checks the download against `SHA256SUMS`.
- Claude Code plugin and marketplace in the repository (`/plugin install aw@aw`); with the plugin on, the settings
  installer only adds the task-list switch and `aw install` leaves the skill to the plugin.
- The skill follows the Agent Skills format (`compatibility`, `metadata.version`); `aw install` works with a skill
  folder installed by `npx skills`.
- `tools/release.py` keeps the generated files in step.

### 1.2.0 (2026-12-14)

- Claude Code: changes made by a subagent are recorded under the subagent's name instead of `claude`.

### 1.1.0 (2026-12-13)

- `aw uninstall` and `aw hook <harness> uninstall`: remove what aw installed; the task-list switches stay unless
  you name the harness (`--claude-code`, `--opencode`).
- Two machines: `aw check` finds conflict copies, git conflict markers and one ID on two files, and aw refuses
  writes until they are fixed; `aw renumber` fixes a duplicate ID; unreadable `.aw/` state is rebuilt; the
  session warns when another machine wrote last.
- Claude Code hooks log to `~/.claude/aw-hooks.log`.

### 1.0.0 (2026-12-13)

- Workspace format 2: tasks, docs and decisions in Backlog.md 1.57.4 format; journal; one writer with a lock;
  direct edits recorded; per-agent rounds.
- Statuses with the user inbox (`@user`, `needs-user`); `aw obsolete` with a reason.
- Format check on every command; `aw migrate` (dry run and in place, originals kept in `legacy-v1/`).
- Integrations: Claude Code (hooks), opencode/OpenChamber (plugin), oh-my-pi (extension and todo backend).
- `/tasks` (board, `browser`, `stop`) and `/hand-off` in every integrated harness.
- `aw install` (`~/.agents/skills`, Claude Code link) and `aw install command --path`.

## Development

```bash
python3 -m unittest discover -s tests          # from this folder; Backlog.md tests run if `backlog` is installed
```

Everything except `aw.py`, the README and the tests is generated: `SKILL.md` (from the `SKILL_MD` text in
`aw.py`), the Claude Code plugin files, the version pinned in `install.sh` and `SHA256SUMS`. After changing
`aw.py`, run `python3 tools/release.py`; a test fails if any of them is out of date.

To release:

1. change `AW_VERSION` in `aw.py` and add its section under [Versions](#versions) (a test checks it);
2. `python3 tools/release.py`, then run the tests;
3. commit (yourself), then `python3 tools/release.py --tag` (tags vX.Y.Z only on a clean tree with passing tests),
   then `git push && git push --tags`. `install.sh` downloads from the tag, so the tag
   must exist before anyone runs the new installer. The opencode plugin and the omp extension are also embedded in `aw.py`; their TypeScript is
type-checked and exercised with a simulated host during development.

## License

BSD 3-Clause; see [LICENSE](LICENSE). Contributors follow the [Code of Conduct](CODE_OF_CONDUCT.md).

## Design choices

| Choice | Why |
|---|---|
| Backlog.md files sit in `.agents-workspace/backlog/`, not directly in `.agents-workspace/` | With any other folder name, Backlog.md 1.57.4 puts its config file in the project root, which would break "one private folder" |
| Task format pinned to Backlog.md 1.57.4 | Checked by creating files with it and reading them back; filename rules matched on 14 sample titles |
| Statuses: Unknown, To Do, In Progress, Blocked, Help Needed, Done; new tasks start at To Do | Backlog.md treats only the last status (Done) as finished |
| Obsolete is not a status: `aw obsolete` requires a reason, labels the task, and moves it to the archive | It leaves the board but keeps its ID, comments and journal history |
| Unknown and Help Needed put `@user` first with the label `needs-user`; removed when the task moves on, only if aw added them | `aw list --owner user` is your inbox; tasks you assigned yourself stay yours |
| Every command checks the workspace format; format 1, unmarked, older or newer workspaces are read-only for aw | Protects old projects and stops an older aw from writing a newer format |
| Migration moves originals into `legacy-v1/` only after byte-for-byte checks | Nothing is lost; the workspace holds only the new layout |
| Harness lists hold only the tasks a session works on | Agents treat every open list item as work to do; the full board is `/tasks` |
| Completing a `TASK-…` list item is refused until aw records Done | "Done means checked": criteria ticked and a summary written |
| The `aw` command only where you ask (`install command --path`), as a script that runs `python3 aw.py` | No hard-coded folder; nothing outside the skills folders unless you choose |
| `/hand-off` writes notes into the tasks, not a separate file | The folder alone says where every task stands; unfinished tasks stay In Progress and assigned |
| One real copy in `~/.agents/skills`; Claude Code gets a link only when it is installed | The shared folder most harnesses read; nothing is written to `~/.claude` on a machine without Claude Code |
| Every integration (hooks, plugin, extension, `/tasks`) calls the copy that installed it | Updating once updates every harness; no version drift |
| Installers back up first, add only what is missing, keep comments, never overwrite foreign files | Safe to re-run after every update |
| `aw backlog` and `/tasks browser` warn but do not refuse on a format mismatch; the web board listens on 127.0.0.1 only | Backlog.md is a viewer; its server has no authentication |
| omp: your `/todo` done sets Done by user; drop only adds a comment | You are the authority; obsolete needs a reason, so it cannot be automatic |
| Direct edits are recorded as `external`, noticed by whoever ran `aw round` or `aw check --record` | A file edit carries no author |
| `aw round` remembers each agent's position in the journal | Each agent sees only what changed since its own last round |
| Concurrent writers are serialised with a file lock | Tested with 16 parallel writers: unique IDs, no lost lines |
| No check for a newer copy of aw elsewhere | Would need a reference location; only a newer *workspace format* is detected |
