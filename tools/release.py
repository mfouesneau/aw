#!/usr/bin/env python3
"""Keep the files generated from aw.py in step with it.

    python3 tools/release.py           rewrite them (after changing aw.py or AW_VERSION)
    python3 tools/release.py --check   exit 1 and list what is out of date (the tests run this)
    python3 tools/release.py --tag     tag v<AW_VERSION>: only on a clean, committed tree whose generated files are up
                                       to date, with a changelog section and passing tests; never commits or pushes

Generated: skills/agents-workspace/SKILL.md, the Claude Code plugin (.claude-plugin/, hooks/, commands/, bin/aw),
the version pinned in install.sh, and SHA256SUMS (checked by install.sh).

To release: change AW_VERSION in aw.py, add its section to the README changelog ("### X.Y.Z (date)"), run this
script, commit (yourself), then `python3 tools/release.py --tag` and push (yourself). install.sh downloads from the
tag.
"""

import hashlib
import re
import subprocess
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


def git(*args):
    return subprocess.run(["git"] + list(args), cwd=str(ROOT), capture_output=True, text=True)


def tag():
    """Tag v<AW_VERSION> on HEAD, or refuse with the reasons and change nothing."""
    v = aw.AW_VERSION
    problems = []
    if git("status", "--porcelain").stdout.strip():
        problems.append("uncommitted changes: commit the release first")
    for rel, text in wanted().items():
        path = ROOT / rel
        if not path.exists() or path.read_text(encoding="utf-8") != text:
            problems.append("generated files out of date: run python3 tools/release.py")
            break
    if not re.search(r"(?m)^### %s \(" % re.escape(v), (ROOT / "README.md").read_text(encoding="utf-8")):
        problems.append("no changelog section \"### %s (date)\" in README.md" % v)
    if git("rev-parse", "-q", "--verify", "refs/tags/v%s" % v).returncode == 0:
        problems.append("tag v%s already exists" % v)
    if not problems:
        r = subprocess.run([sys.executable, "-m", "unittest", "discover", "tests"], cwd=str(ROOT),
                           capture_output=True, text=True)
        if r.returncode:
            problems.append("tests fail: " + " ".join((r.stdout + r.stderr).strip().splitlines()[-1:]))
    if problems:
        print("not tagged:\n  " + "\n  ".join(problems))
        return 1
    r = git("tag", "v%s" % v)
    if r.returncode:
        print("not tagged: " + r.stderr.strip())
        return 1
    print("tagged v%s at %s. Push when ready: git push && git push --tags" % (v, git("rev-parse", "--short", "HEAD").stdout.strip()))
    return 0


def main(argv):
    if "--tag" in argv:
        return tag()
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
