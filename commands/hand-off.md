---
description: Hand off this session, with a note on every task touched so anyone can continue
allowed-tools: Bash(python3:*)
---

<!-- agents-workspace /hand-off command -->
<!-- aw-version: 1.3.0 -->

!`python3 "${CLAUDE_PLUGIN_ROOT}/skills/agents-workspace/scripts/aw.py" handoff --by "${AW_AGENT:-claude}" --harness claude-code`

Follow the hand-off steps above for this session. Record every change with aw, using your own name as --by and --harness claude-code. $ARGUMENTS
