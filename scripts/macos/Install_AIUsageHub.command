#!/bin/zsh
set -euo pipefail

HERE="${0:A:h}"
SRC_APP="${HERE}/AIUsageHub.app"
DEST_APP="/Applications/AIUsageHub.app"

if [[ ! -d "${SRC_APP}" ]]; then
  echo "Error: AIUsageHub.app not found next to Install_AIUsageHub.command" >&2
  exit 1
fi

pkill -f "AIUsageHub.app/Contents/MacOS/AIUsageHub" 2>/dev/null || true
sleep 0.3
rm -rf "${DEST_APP}"
cp -R "${SRC_APP}" "${DEST_APP}"
xattr -cr "${DEST_APP}" 2>/dev/null || true
open -a "${DEST_APP}" --args --present
echo "Installed AI Usage Hub to ${DEST_APP}"
