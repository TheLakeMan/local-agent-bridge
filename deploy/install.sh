#!/bin/sh
set -eu

if [ "$#" -ne 0 ]; then
    printf 'Usage: %s\n' "$0" >&2
    exit 2
fi

deploy_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd -P)
checkout=${deploy_dir%/deploy}
case "$checkout" in
    *'
'*|*\\|*[[:space:]])
        printf 'Unsupported checkout path for systemd: %s\n' "$checkout" >&2
        exit 1
        ;;
esac
escaped_checkout=$(printf '%s' "$checkout" | sed 's/%/%%/g; s/[\\&|]/\\&/g')
unit_dir="$HOME/.config/systemd/user"
mkdir -p -- "$unit_dir"
unit=$(mktemp -- "$unit_dir/.agent-bridge.XXXXXXXX")
trap 'rm -f -- "$unit"' EXIT
sed "s|^WorkingDirectory=/opt/agent-bridge$|WorkingDirectory=$escaped_checkout|" \
    "$deploy_dir/agent-bridge.service" > "$unit"
chmod 0644 -- "$unit"
mv -fT -- "$unit" "$unit_dir/agent-bridge.service"
systemctl --user daemon-reload
systemctl --user enable --now agent-bridge.service
