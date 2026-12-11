#!/bin/sh
set -eu
umask 077

sans=$(python3 - "$@" <<'PY'
from ipaddress import ip_address
import re
import sys

label = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
sans = ["DNS:localhost", "IP:127.0.0.1"]
for arg in sys.argv[1:]:
    kind, _, value = arg.partition(":")
    if kind == "IP" and "%" not in value:
        try:
            sans.append(f"IP:{ip_address(value)}")
            continue
        except ValueError:
            pass
    if kind == "DNS" and len(value) <= 253 and re.fullmatch(rf"{label}(?:\.{label})*", value):
        sans.append(arg)
        continue
    sys.exit(f"Invalid SAN {arg!r}. Use IP:192.0.2.10 or DNS:bridge.example.")
print(",".join(sans))
PY
)

config_dir="$HOME/.config/agent-bridge"
cert="$config_dir/cert.pem"
key="$config_dir/key.pem"

for file in "$cert" "$key"; do
    if [ -e "$file" ] || [ -L "$file" ]; then
        printf 'Refusing to replace existing file: %s\n' "$file" >&2
        exit 1
    fi
done

mkdir -p -- "$config_dir"
if [ -L "$config_dir" ] || [ "$(stat -c %a -- "$config_dir")" != 700 ]; then
    printf 'Use a real certificate directory with mode 0700: %s\n' "$config_dir" >&2
    exit 1
fi

stage=$(mktemp -d -- "$config_dir/.selfsigned.XXXXXXXX")
cleanup() {
    if [ "$key" -ef "$stage/key.pem" ] && ! [ "$cert" -ef "$stage/cert.pem" ]; then
        rm -- "$key"
    fi
    rm -f -- "$stage/cert.pem" "$stage/key.pem"
    rmdir -- "$stage"
}
trap cleanup EXIT
trap 'exit 1' HUP INT TERM

openssl req -x509 -newkey rsa:2048 -nodes -sha256 -days 3650 \
    -subj /CN=agent-bridge \
    -addext "subjectAltName=$sans" \
    -out "$stage/cert.pem" -keyout "$stage/key.pem"
chmod 0600 -- "$stage/key.pem"

# Publish the key first so competing runs cannot mix certificates and keys.
ln -T -- "$stage/key.pem" "$key"
ln -T -- "$stage/cert.pem" "$cert"
printf 'Created the Agent Bridge certificate and key.\n'
