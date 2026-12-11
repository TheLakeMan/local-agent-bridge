#!/bin/sh
set -eu

exec openssl x509 -in "$HOME/.config/agent-bridge/cert.pem" -noout -fingerprint -sha256
