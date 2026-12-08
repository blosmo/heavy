#!/bin/sh
# Install the heavy root helper on a job host. Run as root (or with --destdir to stage the files only).
#
#   sudo sh install-root-helper.sh --user CIUSER --job-root DIR [--job-root DIR ...]
#        [--ci-slice NAME.slice] [--copy-scope-uid UID ...] [--destdir DIR]
#
# Installs, all root:root:
#   /usr/local/libexec/heavy/root-helper      0755  (heavy_root_helper.py from this folder)
#   /etc/heavy/root-helper.json               0644  job roots, CI slice and UIDs
#   /etc/sudoers.d/heavy-root-helper          0440  CIUSER ALL=(root) NOPASSWD: /usr/local/libexec/heavy/root-helper
# The sudoers file is checked with `visudo -cf` before it is moved into place.
set -eu

HELPER_PATH=/usr/local/libexec/heavy/root-helper
CONFIG_PATH=/etc/heavy/root-helper.json
SUDOERS_PATH=/etc/sudoers.d/heavy-root-helper
HERE=$(cd "$(dirname "$0")" && pwd)

ci_user=""
ci_slice=""
scope_uids=""
destdir=""
remaining=$#
while [ "$remaining" -gt 0 ]; do
    [ "$remaining" -ge 2 ] || { echo "install-root-helper: missing value for $1" >&2; exit 2; }
    case "$1" in
        --user) ci_user=$2; shift 2 ;;
        --job-root) root=$2; shift 2; set -- "$@" "$root" ;;
        --ci-slice) ci_slice=$2; shift 2 ;;
        --copy-scope-uid)
            case "$2" in ''|*[!0-9]*) echo "install-root-helper: bad copy-scope UID" >&2; exit 2 ;; esac
            scope_uids="$scope_uids $2"; shift 2 ;;
        --destdir) destdir=$2; shift 2 ;;
        *) echo "install-root-helper: unknown argument: $1" >&2; exit 2 ;;
    esac
    remaining=$((remaining - 2))
done
[ -n "$ci_user" ] && [ "$#" -gt 0 ] || { echo "install-root-helper: --user and --job-root are required" >&2; exit 2; }
case "$ci_user" in *[!A-Za-z0-9._-]*|-*) echo "install-root-helper: bad user name" >&2; exit 2 ;; esac
if [ -z "$destdir" ] && [ "$(id -u)" != 0 ]; then
    echo "install-root-helper: run as root (or give --destdir to stage the files)" >&2
    exit 2
fi
if [ -z "$ci_slice" ] && command -v id >/dev/null 2>&1 && uid=$(id -u "$ci_user" 2>/dev/null); then
    [ "$(uname -s)" = Linux ] && ci_slice="user-$uid.slice"
fi

config=$(/usr/bin/python3 -B -I - "$HERE/heavy_root_helper.py" "$ci_slice" "$scope_uids" "$@" <<'PY'
import json, os, runpy, sys

helper_path, slice_name, scope_uids, *roots = sys.argv[1:]
helper = runpy.run_path(helper_path)
config = {"job_roots": roots, "ci_slice": slice_name or None,
          "copy_scope_uids": [int(uid) for uid in scope_uids.split()]}
try:
    config = helper["parse_config"](config)
except helper["Refused"] as error:
    sys.exit("install-root-helper: %s" % error)
for root in roots:
    if os.path.realpath(root) != root:
        sys.exit("install-root-helper: configured root must have no symlink: %r" % root)
print(json.dumps(config, indent=1))
PY
)

owner_args() {
    # root:root on a real install; the staging user owns a --destdir copy
    if [ -z "$destdir" ]; then echo "-o 0 -g 0"; fi
}

mkdir -p "$destdir$(dirname "$HELPER_PATH")" "$destdir$(dirname "$CONFIG_PATH")" "$destdir$(dirname "$SUDOERS_PATH")"
chmod 0755 "$destdir$(dirname "$HELPER_PATH")" "$destdir$(dirname "$CONFIG_PATH")"
/usr/bin/python3 -B -I -c 'import ast, sys; ast.parse(open(sys.argv[1]).read(), feature_version=(3, 9))' "$HERE/heavy_root_helper.py"
install $(owner_args) -m 0755 "$HERE/heavy_root_helper.py" "$destdir$HELPER_PATH"
tmp_config=$(mktemp "$destdir$(dirname "$CONFIG_PATH")/.root-helper.XXXXXX")
printf '%s\n' "$config" > "$tmp_config"
install $(owner_args) -m 0644 "$tmp_config" "$destdir$CONFIG_PATH"
rm -f "$tmp_config"

tmp_sudoers=$(mktemp "$destdir$(dirname "$SUDOERS_PATH")/.heavy-root-helper.XXXXXX")
printf '%s ALL=(root) NOPASSWD: %s\n' "$ci_user" "$HELPER_PATH" > "$tmp_sudoers"
chmod 0440 "$tmp_sudoers"
if command -v visudo >/dev/null 2>&1; then
    visudo -cf "$tmp_sudoers" >/dev/null || { rm -f "$tmp_sudoers"; echo "install-root-helper: visudo check failed" >&2; exit 1; }
elif [ -z "$destdir" ]; then
    rm -f "$tmp_sudoers"; echo "install-root-helper: visudo not found" >&2; exit 1
fi
if [ -z "$destdir" ]; then chown 0:0 "$tmp_sudoers"; fi
mv -f "$tmp_sudoers" "$destdir$SUDOERS_PATH"

echo "installed $destdir$HELPER_PATH, $destdir$CONFIG_PATH, $destdir$SUDOERS_PATH"
