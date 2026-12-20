#!/usr/bin/env bash
# List skills from GitHub and pull (download) them to a destination directory.
# Each non-hidden top-level directory is a skill; its directory name is the skill name.

set -euo pipefail

GITHUB_REPO="eidnoat/skills"
DEFAULT_REF="main"

TMP_DIR=""
SRC_ROOT=""
cleanup() {
  if [ -n "$TMP_DIR" ] && [ -d "$TMP_DIR" ]; then
    rm -rf -- "$TMP_DIR"
  fi
}
trap cleanup EXIT

die() {
  printf 'skills.sh: %s\n' "$*" >&2
  exit 1
}

usage() {
  cat <<USAGE
Usage:
  skills.sh list [--ref REF]
  skills.sh pull NAME [NAME ...] [--output DIR] [--force] [--ref REF]
  skills.sh pull --all [--output DIR] [--force] [--ref REF]

Commands:
  list    Print skill names from github.com/${GITHUB_REPO} at REF
          (default: ${DEFAULT_REF}), one per line.
  pull    Clone github.com/${GITHUB_REPO} at REF (default: ${DEFAULT_REF}) and
          copy the selected skills to <output>/<name>.
          The default output directory is the current working directory.

Options:
  -o, --output DIR  Output directory (default: current directory).
  -f, --force      Overwrite an existing destination skill directory.
      --all        Pull every skill in the repository.
      --ref REF    Git ref (branch or tag) to clone (default: ${DEFAULT_REF}).
  -h, --help       Show this help.

Requires git. A shallow clone is used to list skills, and a sparse checkout is
used for pull. Only SKILL.md and the scripts/, references/ and assets/
directories are copied; .env files, __pycache__ and test/tests directories,
and *.pyc/*.pyo files are skipped.
USAGE
}

validate_skill_name() {
  local name="$1"
  [ -n "$name" ] || die "empty skill name"
  case "$name" in
    */*|.*) die "invalid skill name: $name" ;;
  esac
}

command_list() {
  local ref="$DEFAULT_REF"
  while [ "$#" -gt 0 ]; do
    case "$1" in
      --ref)
        [ "$#" -ge 2 ] || die "--ref requires a value"
        ref="$2"
        shift 2
        ;;
      --ref=*)
        ref="${1#*=}"
        shift
        ;;
      -h|--help)
        usage
        exit 0
        ;;
      *)
        die "unknown argument for list: $1"
        ;;
    esac
  done
  [ -n "$ref" ] || die "--ref must not be empty"
  clone_repo "$ref"
  local src_root="$SRC_ROOT"
  list_cloned_skills "$src_root"
}

clone_repo() {
  local ref="$1" url dest err_file
  command -v git >/dev/null 2>&1 || die "git is required"
  TMP_DIR="$(mktemp -d "${TMPDIR:-/tmp}/skills-pull.XXXXXX")"
  dest="$TMP_DIR/repo"
  url="https://github.com/${GITHUB_REPO}.git"
  err_file="$TMP_DIR/clone.err"
  if ! git clone --quiet --depth 1 --filter=blob:none --sparse \
    --branch "$ref" "$url" "$dest" 2>"$err_file"; then
    cat "$err_file" >&2 || true
    die "failed to clone ${GITHUB_REPO}@${ref} from ${url}"
  fi
  SRC_ROOT="$dest"
}

list_cloned_skills() {
  local repo="$1" name
  while IFS= read -r name; do
    case "$name" in
      ""|.*) continue ;;
    esac
    printf '%s\n' "$name"
  done < <(git -C "$repo" ls-tree -d --name-only HEAD) | LC_ALL=C sort
}

cloned_has_skill() {
  local repo="$1" name="$2"
  git -C "$repo" ls-tree -d --name-only HEAD -- "$name" | grep -Fxq -- "$name"
}

command_pull() {
  local dest="." force=0 all=0 ref="$DEFAULT_REF"
  local names=()
  local arg

  while [ "$#" -gt 0 ]; do
    arg="$1"
    case "$arg" in
      -o|--output)
        [ "$#" -ge 2 ] || die "$arg requires a directory"
        dest="$2"
        shift 2
        ;;
      --output=*|-o=*)
        dest="${arg#*=}"
        shift
        ;;
      -f|--force)
        force=1
        shift
        ;;
      --all)
        all=1
        shift
        ;;
      --ref)
        [ "$#" -ge 2 ] || die "--ref requires a value"
        ref="$2"
        shift 2
        ;;
      --ref=*)
        ref="${arg#*=}"
        shift
        ;;
      -h|--help)
        usage
        exit 0
        ;;
      --)
        shift
        while [ "$#" -gt 0 ]; do
          names+=("$1")
          shift
        done
        ;;
      -*)
        die "unknown option: $arg (try --help)"
        ;;
      *)
        names+=("$arg")
        shift
        ;;
    esac
  done

  if [ "$all" -eq 1 ] && [ "${#names[@]}" -gt 0 ]; then
    die "use either skill names or --all, not both"
  fi
  if [ "$all" -eq 0 ] && [ "${#names[@]}" -eq 0 ]; then
    die "specify at least one skill name or --all"
  fi
  [ -n "$ref" ] || die "--ref must not be empty"

  if [ "$all" -eq 0 ]; then
    local name
    for name in "${names[@]}"; do
      validate_skill_name "$name"
    done
  fi

  mkdir -p -- "$dest" || die "cannot create destination directory: $dest"
  local dest_abs
  dest_abs="$(cd -- "$dest" && pwd -P)" || die "cannot resolve destination directory: $dest"

  clone_repo "$ref"
  local src_root="$SRC_ROOT"

  local selected=()
  if [ "$all" -eq 1 ]; then
    local line
    while IFS= read -r line; do
      [ -n "$line" ] && selected+=("$line")
    done < <(list_cloned_skills "$src_root")
    [ "${#selected[@]}" -gt 0 ] || die "no skills found in ${GITHUB_REPO}@${ref}"
  else
    local name
    for name in "${names[@]}"; do
      cloned_has_skill "$src_root" "$name" \
        || die "unknown skill: $name (not found in ${GITHUB_REPO}@${ref})"
      selected+=("$name")
    done
  fi

  local sparse_err="$TMP_DIR/sparse.err"
  if ! git -C "$src_root" sparse-checkout set --cone "${selected[@]}" 2>"$sparse_err"; then
    cat "$sparse_err" >&2 || true
    die "failed to check out selected skills from ${GITHUB_REPO}@${ref}"
  fi

  local target
  for name in "${selected[@]}"; do
    target="$dest_abs/$name"
    if [ -e "$target" ] || [ -L "$target" ]; then
      if [ "$force" -ne 1 ]; then
        die "destination already exists: $target (use --force to overwrite)"
      fi
      rm -rf -- "$target"
    fi
    mkdir -p -- "$target"
    if [ -f "$src_root/$name/SKILL.md" ]; then
      cp -a -- "$src_root/$name/SKILL.md" "$target/SKILL.md"
    fi
    local subdir
    for subdir in scripts references assets; do
      if [ -d "$src_root/$name/$subdir" ]; then
        cp -a -- "$src_root/$name/$subdir" "$target/$subdir"
      fi
    done
    find "$target" -type f -name '.env' -delete
    find "$target" -type d -name '__pycache__' -prune -exec rm -rf -- {} +
    find "$target" -type d \( -name 'test' -o -name 'tests' \) -prune -exec rm -rf -- {} +
    find "$target" -type f \( -name '*.pyc' -o -name '*.pyo' \) -delete
    printf 'pulled %s -> %s\n' "$name" "$target"
  done
}

if [ "$#" -eq 0 ]; then
  usage >&2
  exit 2
fi

command="$1"
shift
case "$command" in
  list)
    command_list "$@"
    ;;
  pull)
    command_pull "$@"
    ;;
  help|-h|--help)
    usage
    ;;
  *)
    die "unknown command: $command (try --help)"
    ;;
esac
