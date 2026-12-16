[Unit]
Description=@project@
After=network.target

[Service]
Type=simple
User=@user@
Group=@group@
WorkingDirectory=@path@
@environment@ExecStart=@path@/.venv/bin/python -m @package@
Restart=on-failure
RestartSec=5s
StandardOutput=journal
StandardError=journal
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=full
UMask=0077

[Install]
WantedBy=multi-user.target
