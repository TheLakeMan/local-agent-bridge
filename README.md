# Agent Bridge

Agent Bridge is a small Python service that runs allowlisted tasks through a file-backed queue and returns their results over HTTP or HTTPS.

## Architecture

- **File-backed queue.** JSON task packets move from inbox to claimed to archived. The worker holds a file lock while claiming and running a task. Each transition records a timestamp in a status file and an audit log. Completed tasks produce a reply artifact and an acknowledgment.
- **HTTP API.** The server accepts an echo or an allowlisted command, processes it during the POST, and returns a message ID. Clients use that ID to retrieve the reply. Request sizes, connection counts and per-IP request rates are bounded.
- **Authentication and TLS.** Message routes require a shared bearer token. The health route is public. Provide a certificate and key to enable TLS 1.2 or later.
- **Diagnostics and failsafe.** Fixed commands report queue, Git, system and service status. The Linux and systemd adapters can check or control supported agents and schedule a bridge restart after saving the reply. Control actions have a per-target cooldown, and stops check for active Codex and Claude work before signaling.

## Requirements

Use Linux with Python 3.11 or 3.12, the versions in CI. The Python code uses only the standard library. OpenSSL is required to generate certificates and run the TLS tests. The examples use curl. Git and a systemd user manager are needed for the corresponding diagnostics or deployment features.

## Loopback quickstart

From the repository root, start the server. It generates a token on first launch and stores it in a private directory. The HTTP server stores its queue under `~/.local/share/agent-bridge` by default.

```sh
python3 -m server --bind 127.0.0.1
```

From a second terminal, check health and send a message. The curl configuration on stdin keeps the token out of curl's arguments.

```sh
curl -fsS http://127.0.0.1:8787/health

bridge_request() {
  printf 'header = "Authorization: Bearer %s"\n' "$(cat "$HOME/.config/agent-bridge/token")" |
    curl -fsS --config - "$@"
}

bridge_request -H 'Content-Type: application/json' \
  --data '{"text":"Hello from Agent Bridge","from":"example-agent"}' \
  http://127.0.0.1:8787/messages

# Replace example-id with the id returned by the POST.
bridge_request http://127.0.0.1:8787/messages/example-id/reply
```

| Route | Response |
| --- | --- |
| `GET /health` | `200` with `ok`. |
| `POST /messages` | `201` with a JSON `id`. |
| `GET /messages/<id>/reply` | `200` with the saved reply, or `409` if the task has failed or is unfinished. An unknown ID returns `404`. |

To try the local worker separately, run `python3 -m bridge submit example-001 echo 'Hello from the queue' --from example-agent`, then `python3 -m bridge run-once` and `python3 -m bridge status example-001`. The CLI keeps its queue in the checkout.

## TLS setup

Stop the foreground HTTP server before reusing its port. Generate a self-signed certificate and start the HTTPS server.

```sh
./deploy/make-selfsigned.sh
python3 -m server --bind 127.0.0.1 \
  --cert "$HOME/.config/agent-bridge/cert.pem" \
  --key "$HOME/.config/agent-bridge/key.pem"
```

From another terminal, trust the public certificate for the loopback request.

```sh
curl -fsS --cacert "$HOME/.config/agent-bridge/cert.pem" https://localhost:8787/health
```

The generator includes `localhost` and `127.0.0.1` by default and refuses to overwrite an existing certificate or key. For a new certificate with additional identities, pass arguments such as `IP:192.0.2.10 DNS:bridge.example`. On a separate client, obtain the public certificate and verify its fingerprint using a trusted channel. Run `./deploy/show-fingerprint.sh` on the server to display it.

## Optional systemd user service

Generate the certificate first, then run `./deploy/install.sh` from the checkout. The installer renders the checkout path into a user unit and starts the service on loopback with TLS. Check it with `systemctl --user status agent-bridge.service`. After reinstalling an updated unit for a running service, use `systemctl --user restart agent-bridge.service`. Run `./deploy/uninstall.sh` to remove the unit.

## Commands and scope

Send a command as `{"type":"command","command":"bridge_status"}` in an authenticated POST. The allowlist accepts fixed command names with no client-supplied arguments. `bridge_git` inspects the checkout containing the source. Set `AGENT_BRIDGE_SECONDARY_REPO` to an absolute repository path in the server environment to use `secondary_repo_git`.

The Codex and Claude failsafe commands depend on their local CLIs and process conventions. For the optional Grok Bot adapter, set `AGENT_BRIDGE_GROKBOT_EXECUTABLE` and, for desktop metadata, `AGENT_BRIDGE_GROKBOT_STATUS_FILE` to absolute paths in the server environment. Failsafe commands run with the service user's access. Process checks are best effort, and stop commands may interrupt interactive sessions.

This project is designed for a trusted operator on one host. All token holders share access to every message and allowed command. Plain HTTP exposes the token and message text in transit. Restrict access to runtime files, which store messages on disk. The worker serializes task execution, stranded claims require manual review, and the queue has no automatic retry or cross-file transaction.

## Tests

```sh
python3 -m unittest discover -v
```

TLS tests generate short-lived certificates and verify HTTPS on loopback. Agent adapters are tested with fixtures and mocks.

## License

[MIT](LICENSE)
