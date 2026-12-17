#!/usr/bin/env bash
# 把服务装成 systemd 开机自启（需要 sudo）。用法：  bash install_service.sh
set -euo pipefail
cd "$(dirname "$0")"; ROOT="$(pwd)"
USER_NAME="${SUDO_USER:-$(id -un)}"
sudo tee /etc/systemd/system/smartslice.service >/dev/null <<UNIT
[Unit]
Description=智能切片服务
After=network-online.target ollama.service

[Service]
User=$USER_NAME
WorkingDirectory=$ROOT/code
ExecStart=$ROOT/runtime/venv/bin/python $ROOT/code/service.py
Restart=on-failure
RestartSec=5
# 单个任务耗时长，不要因为超时被杀
TimeoutStopSec=30

[Install]
WantedBy=multi-user.target
UNIT
sudo systemctl daemon-reload
sudo systemctl enable --now smartslice
sleep 3
systemctl --no-pager status smartslice | head -8
echo "查看日志：  journalctl -u smartslice -f"
