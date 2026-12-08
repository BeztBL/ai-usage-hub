#!/usr/bin/env sh
set -eu

REPO_DIR="$(CDPATH= cd -- "$(dirname -- "$0")/../.." && pwd)"
DATA_DIR="${AI_USAGE_HUB_DATA_DIR:-${XDG_DATA_HOME:-$HOME/.local/share}/AIUsageHub}"
STAGE_DIR="${DATA_DIR}/.stage-$$"
PY_BIN="${PYTHON:-$(command -v python3 || true)}"

if [ -z "$PY_BIN" ]; then
  echo "Error: python3 (3.9+) is required." >&2
  exit 1
fi
"$PY_BIN" -c "import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)" || {
  echo "Error: Python 3.9 or newer is required." >&2
  exit 1
}

mkdir -p "$STAGE_DIR/assets"
chmod 700 "$DATA_DIR" "$STAGE_DIR"
for f in compat.py discovery.py gemini_usage.py engine.py win_tray.py desktop_app.py linux_app.py dashboard.html pricing.default.json LICENSE; do
  cp "$REPO_DIR/$f" "$STAGE_DIR/$f"
done
cp "$REPO_DIR/assets/app.png" "$STAGE_DIR/assets/app.png"
cp "$REPO_DIR/assets/app.png" "$STAGE_DIR/app.png"

cat > "$STAGE_DIR/start" <<EOF
#!/usr/bin/env sh
exec "$PY_BIN" -B "$DATA_DIR/program/linux_app.py" "\$@"
EOF
chmod +x "$STAGE_DIR/start"

"$PY_BIN" -B "$STAGE_DIR/linux_app.py" --install-stage "$STAGE_DIR"
echo "Installed AI Usage Hub to $DATA_DIR/program"
"$DATA_DIR/program/start" --url || true
