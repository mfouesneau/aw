#!/usr/bin/env python3
"""Keep the files generated from aw.py in step with it.

    python3 tools/release.py           rewrite them (after changing aw.py or AW_VERSION)
    python3 tools/release.py --check   exit 1 and list what is out of date (the tests run this)

Generated: skills/agents-workspace/SKILL.md, the Claude Code plugin (.claude-plugin/, hooks/, commands/, bin/aw),
the version pinned in install.sh, and SHA256SUMS (checked by install.sh).

To release: change AW_VERSION in aw.py, add its section to the README changelog, run this script, run the tests,
commit, then `git tag vX.Y.Z && git push && git push --tags`. install.sh downloads from the tag.
"""

import hashlib
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "skills" / "agents-workspace" / "scripts" / "aw.py"
sys.path.insert(0, str(SCRIPT.parent))
import aw  # noqa: E402

EXECUTABLE = {"bin/aw", "install.sh"}


def wanted():
    files = {"skills/agents-workspace/SKILL.md": aw.SKILL_MD}
    files.update(aw.claude_plugin_files())
    install = (ROOT / "install.sh").read_text(encoding="utf-8")
    files["install.sh"] = re.sub(r'(?m)^AW_PINNED="[^"]*"', 'AW_PINNED="%s"' % aw.AW_VERSION, install, count=1)
    sums = []
    for rel in ("skills/agents-workspace/scripts/aw.py", "skills/agents-workspace/SKILL.md"):
        data = SCRIPT.read_bytes() if rel.endswith("aw.py") else files[rel].encode("utf-8")
        sums.append("%s  %s" % (hashlib.sha256(data).hexdigest(), rel))
    files["SHA256SUMS"] = "\n".join(sums) + "\n"
    return files


def main(argv):
    check = "--check" in argv
    stale = []
    for rel, text in wanted().items():
        path = ROOT / rel
        current = path.read_text(encoding="utf-8") if path.exists() else None
        mode_ok = rel not in EXECUTABLE or (path.exists() and path.stat().st_mode & 0o111)
        if current == text and mode_ok:
            continue
        stale.append(rel)
        if not check:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
            if rel in EXECUTABLE:
                path.chmod(0o755)
    if check:
        if stale:
            print("out of date (run python3 tools/release.py): " + ", ".join(stale))
            return 1
        print("aw %s: generated files are up to date" % aw.AW_VERSION)
        return 0
    print(("updated: " + ", ".join(stale)) if stale else "nothing to update")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
