#!/usr/bin/env bash
# Install the single systemd service for RxLens (backend + frontend).
# Run from project root: ./deploy/install-service.sh
# Requires sudo for copying to /etc/systemd/system and systemctl.

set -e
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
SVC_NAME="smartparcha"
CURRENT_USER="${SUDO_USER:-$USER}"

echo "Project root: $PROJECT_ROOT"
echo "Service user: $CURRENT_USER"

sudo cp "$SCRIPT_DIR/smartparcha.service" /etc/systemd/system/
sudo sed -i "s|/home/psingh/medgemma/smartparcha-live|$PROJECT_ROOT|g" /etc/systemd/system/smartparcha.service
sudo sed -i "s|User=psingh|User=$CURRENT_USER|g" /etc/systemd/system/smartparcha.service
sudo sed -i "s|Group=psingh|Group=$CURRENT_USER|g" /etc/systemd/system/smartparcha.service

sudo systemctl daemon-reload
sudo systemctl enable "$SVC_NAME"
sudo systemctl start "$SVC_NAME"
echo "Service $SVC_NAME enabled and started."
echo "  status: sudo systemctl status $SVC_NAME"
echo "  logs:   journalctl -u $SVC_NAME -f"
echo "  stop:   sudo systemctl stop $SVC_NAME"
echo "  frontend: http://$(hostname -I | awk '{print $1}'):3010  backend API: http://$(hostname -I | awk '{print $1}'):8010"
