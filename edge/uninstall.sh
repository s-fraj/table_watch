#!/usr/bin/env bash
# Remove the TableWatch camera box. Add --purge to also delete the software folder and settings.
set -euo pipefail
[[ $EUID -eq 0 ]] || { echo "Run with sudo."; exit 1; }
systemctl disable --now tablewatch-edge 2>/dev/null || true
rm -f /etc/systemd/system/tablewatch-edge.service; systemctl daemon-reload
if [[ "${1:-}" == "--purge" ]]; then rm -rf /opt/tablewatch-edge /etc/tablewatch; userdel tablewatch 2>/dev/null || true; fi
echo "Removed."
