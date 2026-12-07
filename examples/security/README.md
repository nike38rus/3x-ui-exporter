# Secret Files Reference for 3x-ui-exporter

This directory documents the secret file format used by `--web.basic-auth-password-file` (`WEB_BASIC_AUTH_PASSWORD_FILE`) and `--web.bearer-token-file` (`WEB_BEARER_TOKEN_FILE`).

## Secret File Format

Secret files are plain text files containing the raw credential:

- **Format**: Single-line UTF-8 string containing the raw password or bearer token.
- **Whitespace Handling**: Leading and trailing whitespace, carriage returns (`\r`), and line feeds (`\n`) are automatically trimmed on startup.
- **Validation**: Empty files or files containing only whitespace are rejected at startup with an informative configuration error.
- **Permissions**: Recommended file permissions are `0600` (readable only by the exporter process owner or `DynamicUser`).

### Example Files

- [`basic-auth-password.example`](basic-auth-password.example): Sample secret file containing an HTTP Basic Auth password.
- [`bearer-token.example`](bearer-token.example): Sample secret file containing an HTTP Bearer Token.

---

## Integration Patterns

### 1. Docker Compose / Swarm Secrets

```yaml
services:
  exporter:
    image: ghcr.io/nike38rus/3x-ui-exporter:latest
    environment:
      XUI_URL: http://127.0.0.1:2053
      XUI_API_TOKEN: ${XUI_API_TOKEN}
      WEB_BEARER_TOKEN_FILE: /run/secrets/bearer_token
    secrets:
      - bearer_token

secrets:
  bearer_token:
    file: ./secrets/bearer_token.txt
```

### 2. Kubernetes Secret Volume Mount

```yaml
apiVersion: apps/v1
kind: Deployment
metadata:
  name: 3x-ui-exporter
spec:
  template:
    spec:
      containers:
        - name: exporter
          image: ghcr.io/nike38rus/3x-ui-exporter:latest
          args:
            - "--xui-url=http://127.0.0.1:2053"
            - "--xui-api-token=$(XUI_API_TOKEN)"
            - "--web.bearer-token-file=/etc/secrets/bearer-token"
          volumeMounts:
            - name: scrape-token
              mountPath: /etc/secrets
              readOnly: true
      volumes:
        - name: scrape-token
          secret:
            secretName: prometheus-scrape-token
```

### 3. Systemd Credentials

```ini
[Service]
LoadCredential=bearer-token:/etc/3x-ui-exporter/bearer.token
Environment="WEB_BEARER_TOKEN_FILE=%d/bearer-token"
```

### Systemd TLS Rotation

The installer configures `3x-ui-exporter-tls-sync.service` and
`3x-ui-exporter-tls-sync.timer` when `TLS_CERT_SOURCE` and `TLS_KEY_SOURCE` are
configured. The oneshot service runs as root, reads fresh `LoadCredential`
snapshots and stages both files before replacing the runtime copies in
`/run/3x-ui-exporter-tls`. Source files may remain root-only, including files
under `/root` and certificate-renewal symlinks. Their permissions are unchanged.

The runtime directory is `root:xui-exporter-tls` with mode `0750`; the copies
are `0640`. The exporter keeps `DynamicUser=yes` and receives read-only access
through `SupplementaryGroups=xui-exporter-tls`. Do not add other users to this
dedicated group. The helper uses `ProtectSystem=strict` and `ProtectHome=true`;
systemd loads credentials before applying its filesystem sandbox.

An initial synchronization must succeed before the exporter starts. The timer
refreshes the copies every minute while the exporter is running. On new TLS
handshakes, the exporter checks those copies at most once per minute, so allow
about two minutes for a rotation to become visible (and a new handshake if the
client keeps its existing connection open). Exporter v1.7.3 or later is required.
Certificate issuance and renewal still belong to your ACME client or other
certificate-management tool. The client CA file for mTLS is not reloaded.

If synchronization fails, existing copies remain available; inspect
`journalctl -u 3x-ui-exporter-tls-sync.service`. If a copied pair is invalid or
temporarily mismatched, the running exporter keeps its last valid certificate
and logs a warning. A restart still requires valid, readable source files.

Run the updated installer with `update` once to migrate an existing installation.
This setup step restarts the exporter; subsequent rotations do not. The original
environment file is preserved: explicit TLS flags in the generated service
override older `/run/credentials/...` paths. `config-tls` also configures the new
helper and timer. Stopping the exporter stops the timer; uninstall removes both
units and their runtime copies. The dedicated group is left in place.

Updates snapshot the main service, TLS helper and timer together. A failed
update restores their previous contents and removes units introduced by a first
migration. If restoration fails, backups are retained and the error is reported.
Snapshots preserve symlinks, including systemd masks (`/dev/null`), and empty-file
masks. The installer
preserves an optional timer mask and refuses installation, updates or TLS
configuration when the main service or TLS helper is masked; unmask those
services explicitly before retrying. Unit writes and restores use temporary
files and atomic renames, without opening or changing permissions on link targets.
Other existing unit symlinks are rejected during generation rather than followed.
If stopping the TLS units or cleaning their runtime keys fails, uninstall stops
with an error and preserves the unit files, binary and configuration for a retry.
Resolve the reported systemd/filesystem error, then rerun uninstall.

The full integration check is [`scripts/test-systemd-tls.py`](../../scripts/test-systemd-tls.py).
Run it only as root in a disposable Linux machine with systemd as PID 1 and no
existing exporter installation:

```sh
python3 scripts/test-systemd-tls.py --disposable-systemd-vm \
  --installer "$PWD/install.sh" --binary "$PWD/bin/3x-ui-exporter-linux-arm64" \
  --report /tmp/systemd-tls-report.json
```

Choose the binary matching the test machine's architecture. The test uses the
normal one-minute intervals, exercises timer-driven rotation and failure
recovery, checks the real `DynamicUser` permissions, and uninstalls its test
service on success. Platform overrides must not disable `LoadCredential` or the
units' sandbox settings. It requires Python 3.9+, OpenSSL and `nsenter`.

For rollback and cleanup failure handling, run
[`scripts/test-systemd-tls-rollback.py`](../../scripts/test-systemd-tls-rollback.py)
on a separate disposable systemd machine with no exporter installation:

```sh
python3 scripts/test-systemd-tls-rollback.py --disposable-systemd-machine \
  --installer "$PWD/install.sh" --binary "$PWD/bin/3x-ui-exporter-linux-arm64" \
  --report /tmp/systemd-tls-rollback-report.json
```

This check injects a failed update self-test, verifies both migration and normal
rollback using real systemd, checks real masks and unchanged `/dev/null` metadata,
then uses a read-only mount to force key cleanup to fail. It confirms that a later
retry removes the keys. It requires Python 3.9+,
OpenSSL, and permission to create a bind mount in the disposable machine.
