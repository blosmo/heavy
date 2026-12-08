#!/usr/bin/env sh
# Idempotent non-root installer for the Heavy CLI and optional Cosmo config templates.
# Does not overwrite existing ~/.config/compute/* files and does not start systemd services.
set -eu

HERE=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
BIN_DIR="${HOME}/.local/bin"
CFG_DIR="${HOME}/.config/compute"
INIT_CONFIG=0

while [ "$#" -gt 0 ]; do
  case "$1" in
    --bin-only)
      INIT_CONFIG=0
      ;;
    --init-config)
      INIT_CONFIG=1
      ;;
    -h|--help)
      cat <<'EOF'
Usage: install-vps.sh [--bin-only | --init-config]

  --bin-only     Install ~/.local/bin/heavy wrapper only (default).
  --init-config  Also copy cosmo/*.cosmo.example.json into ~/.config/compute/
                 when missing (never overwrites existing files).
EOF
      exit 0
      ;;
    *)
      echo "Unknown option: $1" >&2
      exit 2
      ;;
  esac
  shift
done

mkdir -p "$BIN_DIR"
cat > "${BIN_DIR}/heavy" <<EOF
#!/usr/bin/env sh
exec python3 "${HERE}/router/cli/heavy.py" "\$0" "\$@"
EOF
chmod 0755 "${BIN_DIR}/heavy"
echo "Installed ${BIN_DIR}/heavy -> ${HERE}/router/cli/heavy.py"

if [ "$INIT_CONFIG" -eq 1 ]; then
  mkdir -p "$CFG_DIR"
  chmod 0700 "$CFG_DIR"
  for pair in \
    "system.cosmo.example.json:system.json" \
    "site.cosmo.example.json:site.json" \
    "routing.cosmo.example.json:routing.json"; do
    src="${HERE}/cosmo/${pair%%:*}"
    dst="${CFG_DIR}/${pair##*:}"
    if [ -e "$dst" ]; then
      echo "Preserving existing ${dst}"
    else
      cp "$src" "$dst"
      chmod 0600 "$dst"
      echo "Initialized ${dst} from ${pair%%:*}"
    fi
  done
fi

if ! command -v rsync >/dev/null 2>&1; then
  echo "WARNING: rsync (>= 3.1) is not installed on this host; install it (e.g. sudo apt install -y rsync lsof) before running cross-host heavy transfers." >&2
fi
