#!/bin/sh
set -eu

if [ "$#" -gt 1 ] || { [ "$#" -eq 1 ] && [ "$1" != "--remove-token" ]; }; then
    printf 'Usage: %s [--remove-token]\n' "$0" >&2
    exit 2
fi

unit="$HOME/.config/systemd/user/agent-bridge.service"
if [ -e "$unit" ] || [ -L "$unit" ]; then
    systemctl --user disable --now agent-bridge.service
    rm -- "$unit"
    systemctl --user daemon-reload
fi

if [ "$#" -eq 1 ]; then
    rm -f -- "$HOME/.config/agent-bridge/token"
fi
