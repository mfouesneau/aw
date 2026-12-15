---
description: Agents-workspace board (yours first); 'browser' opens the web board, 'stop' stops it, '--done' lists Done
argument-hint: [browser|stop|--done]
allowed-tools: Bash(python3:*)
---

<!-- agents-workspace /tasks command -->
<!-- aw-version: 1.6.1 -->

!`python3 "${CLAUDE_PLUGIN_ROOT}/skills/agents-workspace/scripts/aw.py" board $ARGUMENTS`

Show the board above to the user exactly as printed. Do not run other commands, do not change any task, and add nothing beyond one short line if the output says there is no workspace or a problem.
