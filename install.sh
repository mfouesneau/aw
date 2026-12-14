#!/bin/sh
# aw installer.
#
#   curl -fsSL https://raw.githubusercontent.com/mfouesneau/aw/main/install.sh | sh
#   curl -fsSL https://raw.githubusercontent.com/mfouesneau/aw/main/install.sh | sh -s -- --claude-code --command ~/.local/bin
#
# Without options it installs aw for your user (~/.agents/skills/agents-workspace) and lists what else it can do.
# Run with --help for the options. To remove aw later: aw uninstall (or python3 <aw.py> uninstall).
set -eu

AW_REPO="mfouesneau/aw"
AW_PINNED="1.3.0"   # the release this script installs by default (kept in step by tools/release.py)

usage() {
    cat <<EOF
aw installer (installs aw $AW_PINNED unless --version says otherwise)

  sh install.sh [options]          or   curl -fsSL <url>/install.sh | sh -s -- [options]

  (no option)       install aw for your user: ~/.agents/skills/agents-workspace (+ a Claude Code link)
  --claude-code     also connect Claude Code   (aw hook claude-code install)
  --opencode        also connect opencode / OpenChamber   (aw hook opencode install)
  --omp             also connect oh-my-pi   (aw hook omp install)
  --all             connect every one of those found on this machine
  --command DIR     also write the \`aw\` command into DIR (a folder on your PATH, e.g. ~/.local/bin)
  --version X       install release X instead of $AW_PINNED
  --dry-run         show what would be done; change nothing
  -h, --help        this text

Each step backs up what it edits and is safe to run again. Remove everything with: aw uninstall
EOF
}

die() { echo "aw installer: $*" >&2; exit 1; }

version="$AW_PINNED"; harnesses=""; all=0; cmd_dir=""; dry=""
while [ $# -gt 0 ]; do
    case "$1" in
        --claude-code|--opencode|--omp) harnesses="$harnesses ${1#--}" ;;
        --all) all=1 ;;
        --command) [ $# -ge 2 ] || die "--command needs a folder"; cmd_dir="$2"; shift ;;
        --command=*) cmd_dir="${1#*=}" ;;
        --version) [ $# -ge 2 ] || die "--version needs a version, e.g. 1.3.0"; version="${2#v}"; shift ;;
        --version=*) version="${1#*=}"; version="${version#v}" ;;
        --dry-run) dry="--dry-run" ;;
        -h|--help) usage; exit 0 ;;
        *) usage >&2; die "unknown option: $1" ;;
    esac
    shift
done

# Python 3.8 or newer
PY=""
for p in python3 python; do
    if command -v "$p" >/dev/null 2>&1 && "$p" -c 'import sys; sys.exit(sys.version_info < (3, 8))' 2>/dev/null; then
        PY="$p"; break
    fi
done
[ -n "$PY" ] || die "aw needs Python 3.8 or newer; python3 was not found or is older"

fetch() {  # url file
    if command -v curl >/dev/null 2>&1; then curl -fsSL "$1" -o "$2"
    elif command -v wget >/dev/null 2>&1; then wget -q "$1" -O "$2"
    else die "need curl or wget to download aw"; fi
}

base="${AW_BASE_URL:-https://raw.githubusercontent.com/$AW_REPO/v$version}"
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT INT TERM
echo "aw installer: downloading aw $version"
fetch "$base/skills/agents-workspace/scripts/aw.py" "$tmp/aw.py" || die "could not download aw $version from $base"
fetch "$base/SHA256SUMS" "$tmp/SHA256SUMS" || die "could not download the checksums for aw $version"

want="$(awk '$2 == "skills/agents-workspace/scripts/aw.py" { print $1 }' "$tmp/SHA256SUMS")"
have="$("$PY" -c 'import hashlib, sys; print(hashlib.sha256(open(sys.argv[1], "rb").read()).hexdigest())' "$tmp/aw.py")"
[ -n "$want" ] || die "SHA256SUMS has no line for aw.py; nothing installed"
[ "$want" = "$have" ] || die "checksum mismatch for aw.py (download damaged?); nothing installed"
"$PY" "$tmp/aw.py" --version | grep -q "^aw $version " || die "the download is not aw $version; nothing installed"

# 1. aw itself
"$PY" "$tmp/aw.py" install $dry
aw_py="$HOME/.agents/skills/agents-workspace/scripts/aw.py"
[ -n "$dry" ] && aw_py="$tmp/aw.py"   # nothing was installed: show the rest with the download

# 2. the aw command
if [ -n "$cmd_dir" ]; then
    echo
    "$PY" "$aw_py" install command --path "$cmd_dir" $dry
fi

# 3. harnesses
if [ "$all" = 1 ]; then
    [ -d "$HOME/.claude" ] && harnesses="$harnesses claude-code"
    [ -d "$HOME/.config/opencode" ] && harnesses="$harnesses opencode"
    [ -d "$HOME/.omp" ] && harnesses="$harnesses omp"
fi
done_list=" "
for h in $harnesses; do
    case "$done_list" in *" $h "*) continue ;; esac
    done_list="$done_list$h "
    echo
    echo "connecting $h:"
    "$PY" "$aw_py" hook "$h" install $dry
done

if [ -z "$harnesses" ]; then
    echo
    echo "To connect harnesses too, run the installer again with --claude-code, --opencode, --omp or --all."
fi
