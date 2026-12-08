#!/usr/bin/env sh
set -eu

OS_NAME="$(uname -s)"
SCRIPT_DIR="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"

if [ "$OS_NAME" = "Linux" ]; then
  exec sh "$SCRIPT_DIR/scripts/linux/install.sh"
fi

if [ "$OS_NAME" != "Darwin" ]; then
  echo "Unsupported OS '$OS_NAME'. On Windows, run Install_AIUsageHub_Windows.bat or scripts/windows/install.ps1." >&2
  exit 1
fi

INSTALL_APP="/Applications/AIUsageHub.app"
echo "==> Building native macOS Universal App..."
/bin/zsh "$SCRIPT_DIR/build.sh"

echo "==> Installing to $INSTALL_APP..."
pkill -f "AIUsageHub.app/Contents/MacOS/AIUsageHub" 2>/dev/null || true
rm -rf "$INSTALL_APP"
cp -R "$SCRIPT_DIR/dist/AIUsageHub.app" "$INSTALL_APP"
rm -rf "$SCRIPT_DIR/dist"
xattr -cr "$INSTALL_APP" 2>/dev/null || true

echo "==> Launching AI Usage Hub..."
open -a "$INSTALL_APP" --args --present
echo "Installed and launched: $INSTALL_APP"
