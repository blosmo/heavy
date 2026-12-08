#!/bin/sh
set -eu

cd "$(dirname "$0")/../.."
root=$(pwd -P)
export COMPUTE_SITE_CONFIG="$root/config/site.example.json"
export GIT_AUTHOR_NAME=Demo GIT_AUTHOR_EMAIL=demo@example.invalid
export GIT_COMMITTER_NAME=Demo GIT_COMMITTER_EMAIL=demo@example.invalid
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
repo="$work/repo"

git init -q -b main "$repo"
cp -R "$root/examples/demo/.ci" "$root/examples/demo/check.sh" "$repo/"
git -C "$repo" add -A
git -C "$repo" commit -qm "Add demo checks"

land() {
  git -C "$repo" checkout -q -b "$1" main
  sh -c "$2" sh "$repo"
  git -C "$repo" add -A
  git -C "$repo" commit -qm "$3"
  git -C "$repo" checkout -q main
  git -C "$repo" merge -q --no-ff -m "Merge pull request #$4 from demo/$1" "$1"
}

python3 pipeline/cli.py batch --repo "$repo" --state-file "$work/state.json" --out "$work/first"
land docs 'printf "%s\n" "Demo project" > "$1/README.md"' "Describe the demo" 1
land red 'printf "%s\n" "test \"\$(sum 1 1)\" = 3" >> "$1/check.sh"' "Plant a red check" 2
land notes 'printf "%s\n" "Notes" > "$1/NOTES.md"' "Add notes" 3

cat > "$work/hook.sh" <<'SH'
printf 'hook: event=%s culprit=%s revert=%s failing=%s\n' \
  "$HEAVY_EVENT" "$HEAVY_CULPRIT" "$HEAVY_REVERT_COMMIT" "$HEAVY_FAILING_SPECS" > "$2"
printf '%s\n' "$1" >> "$2"
SH
status=0
python3 pipeline/cli.py batch --repo "$repo" --state-file "$work/state.json" --out "$work/proof" \
  --apply-revert --hook-cmd "sh $work/hook.sh {json} $work/handback.txt" || status=$?
test "$status" = 3
cat "$work/handback.txt"
grep -q '^hook: event=reverted ' "$work/handback.txt"
(cd "$repo" && sh check.sh batch)
git -C "$repo" log --oneline -2
