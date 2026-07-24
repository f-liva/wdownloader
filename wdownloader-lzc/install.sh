#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

echo "=== WDownloader Lazycat Package ==="

cd "${SCRIPT_DIR}"
echo "[1/2] Building package with lzc-cli..."
lzc-cli project build

echo "[2/2] Installing package..."
LPK_FILE=$(find "${SCRIPT_DIR}" -maxdepth 1 -name "*.lpk" -type f | head -1)
if [ -z "${LPK_FILE}" ]; then
    echo "ERROR: No .lpk file found after build. Check lzc-cli output."
    exit 1
fi
lzc-cli app install "${LPK_FILE}"

echo ""
echo "=== Installation complete ==="
echo "Logs: lzc-cli app logs cloud.lazycat.app.wdownloader"
