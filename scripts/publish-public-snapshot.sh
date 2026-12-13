#!/usr/bin/env bash
# Publish a reviewed, allowlisted snapshot without exposing private-repo history.
set -euo pipefail

PUBLIC_REMOTE="${HYDRA_PUBLIC_REMOTE:-https://github.com/Suraj1235/Hydra-aci.git}"
PUBLIC_BRANCH="${HYDRA_PUBLIC_BRANCH:-main}"
REF="${1:-HEAD}"
SOURCE_ROOT="$(git rev-parse --show-toplevel)"
SNAP_DIR="$(mktemp -d)"
MANIFEST="$(mktemp)"
ARCHIVE="$(mktemp)"

trap 'rm -rf "$SNAP_DIR" "$MANIFEST" "$ARCHIVE"' EXIT

# New top-level paths stay private until this list is deliberately reviewed.
PUBLIC_ALLOWLIST=(
  .agents
  .dockerignore
  .env.example
  .gitattributes
  .github
  .gitignore
  AGENTS.md
  AUP.md
  CHANGELOG.md
  CODE_OF_CONDUCT.md
  CONTRIBUTING.md
  Dockerfile
  LICENSE
  README.md
  SECURITY.md
  assets
  benchmarks
  claude-plugin
  codex-plugin
  demo.py
  docs
  examples
  hydra_aci
  pyproject.toml
  requirements.txt
  scripts
  tests
  uv.lock
)

refuse_private_path() {
  local path="$1"
  local lower base
  lower="$(printf '%s' "$path" | tr '[:upper:]' '[:lower:]')"
  base="${lower##*/}"

  case "$lower" in
    private/*|*/private/*|gtm/*|*/gtm/*)
      return 0
      ;;
    plan.md|plan.*.md|plan-*.md|plan_*.md)
      return 0
      ;;
    hydra_master_fix_plan.md|hydra_master_fix_plan.*.md|hydra_master_fix_plan-*.md|hydra_master_fix_plan_*.md)
      return 0
      ;;
  esac

  case "$base" in
    .env|.env.*|*.pem|*.key)
      case "$base" in
        .env.example|.env.sample|.env.template) return 1 ;;
      esac
      return 0
      ;;
    credential.json|credentials.json|credential-*.json|credentials-*.json|credential.*.json|credentials.*.json)
      return 0
      ;;
    token.json|tokens.json|token-*.json|tokens-*.json|token.*.json|tokens.*.json|*-token.json|*-tokens.json)
      return 0
      ;;
  esac

  return 1
}

SOURCE_COMMIT="$(git -C "$SOURCE_ROOT" rev-parse --verify --quiet "$REF^{commit}")" || {
  echo "Refusing public snapshot: invalid source ref '$REF'." >&2
  exit 1
}

while IFS= read -r tracked_path; do
  if refuse_private_path "$tracked_path"; then
    echo "Refusing public snapshot: private file is tracked at '$tracked_path'." >&2
    exit 1
  fi
done < <(git -C "$SOURCE_ROOT" ls-tree -r --name-only "$SOURCE_COMMIT")

ARCHIVE_PATHS=()
for public_path in "${PUBLIC_ALLOWLIST[@]}"; do
  if git -C "$SOURCE_ROOT" cat-file -e "$SOURCE_COMMIT:$public_path" 2>/dev/null; then
    ARCHIVE_PATHS+=("$public_path")
  fi
done

if ((${#ARCHIVE_PATHS[@]} == 0)); then
  echo "Refusing public snapshot: the public allowlist selected no files." >&2
  exit 1
fi

git -C "$SOURCE_ROOT" ls-tree -r --name-only "$SOURCE_COMMIT" -- "${ARCHIVE_PATHS[@]}" >"$MANIFEST"
if [[ ! -s "$MANIFEST" ]]; then
  echo "Refusing public snapshot: the public manifest is empty." >&2
  exit 1
fi

# Build once from the immutable commit. The scanned archive is the exact artifact
# extracted into the public checkout, even if the source branch moves meanwhile.
git -C "$SOURCE_ROOT" archive --format=tar "$SOURCE_COMMIT" -- "${ARCHIVE_PATHS[@]}" >"$ARCHIVE"

if [[ -n "${HYDRA_PYTHON_BIN:-}" ]]; then
  PYTHON_BIN="$HYDRA_PYTHON_BIN"
elif command -v python3 >/dev/null 2>&1; then
  PYTHON_BIN="$(command -v python3)"
elif command -v python >/dev/null 2>&1; then
  PYTHON_BIN="$(command -v python)"
else
  echo "Refusing public snapshot: Python is required for fail-closed secret scanning." >&2
  exit 1
fi

# Scan every regular archive member as raw bytes and normalized UTF-16/NUL text.
# The scanner reports only status; it never prints a matching value or file body.
secret_scan_status=0
"$PYTHON_BIN" - "$ARCHIVE" <<'PY' || secret_scan_status=$?
from __future__ import annotations

import re
import sys
import tarfile


PATTERNS = (
    re.compile(rb"-----BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----"),
    re.compile(rb"sk-(?:ant-)?[A-Za-z0-9_-]{32,}"),
    re.compile(rb"AKIA[0-9A-Z]{16}"),
    re.compile(rb"gh[pousr]_[A-Za-z0-9_]{30,}"),
    re.compile(rb"github_pat_[A-Za-z0-9_]{20,}"),
)


def contains_secret(payload: bytes) -> bool:
    candidates = [payload]
    if b"\x00" in payload:
        candidates.append(payload.replace(b"\x00", b""))
        for encoding in ("utf-16", "utf-16-le", "utf-16-be"):
            try:
                candidates.append(payload.decode(encoding).encode("utf-8"))
            except UnicodeError:
                continue
    return any(pattern.search(candidate) for candidate in candidates for pattern in PATTERNS)


try:
    with tarfile.open(sys.argv[1], mode="r:") as archive:
        for member in archive:
            if not member.isfile():
                continue
            stream = archive.extractfile(member)
            if stream is None:
                raise OSError("archive member could not be read")
            if contains_secret(stream.read()):
                raise SystemExit(10)
except (OSError, tarfile.TarError, UnicodeError, ValueError):
    raise SystemExit(2) from None

raise SystemExit(0)
PY
case "$secret_scan_status" in
  0) ;;
  10)
    echo "Refusing public snapshot: potential secret content detected in the public manifest." >&2
    exit 1
    ;;
  *)
    echo "Refusing public snapshot: secret scan could not complete." >&2
    exit 1
    ;;
esac

git clone --depth 1 --branch "$PUBLIC_BRANCH" "$PUBLIC_REMOTE" "$SNAP_DIR"

cd "$SNAP_DIR"
git config user.name "Suraj Kuncham"
git config user.email "Surajk@wne3.com"

# Start from an empty public tree so source deletions remain deletions in the mirror.
git rm -r -q --ignore-unmatch -- .
tar -xf "$ARCHIVE"

PUBLISH_FILES=()
while IFS= read -r publish_file; do
  PUBLISH_FILES+=("$publish_file")
done <"$MANIFEST"
git add -- "${PUBLISH_FILES[@]}"

if git diff --cached --quiet; then
  echo "Public mirror already matches ${SOURCE_COMMIT:0:12}."
  exit 0
fi

git commit -q -m "Hydra $(date +%Y.%m.%d) - public snapshot

Snapshot of the current release. Private development history remains private;
public release history is preserved. AGPL-3.0-only licensed."

git push origin "HEAD:$PUBLIC_BRANCH"

echo "Published $(git rev-parse --short HEAD) to $PUBLIC_REMOTE."
