# 3x-ui exporter

[![CI](https://github.com/nike38rus/3x-ui-exporter/actions/workflows/ci.yml/badge.svg)](https://github.com/nike38rus/3x-ui-exporter/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/nike38rus/3x-ui-exporter?logo=github)](https://github.com/nike38rus/3x-ui-exporter/releases)
[![Container Image](https://img.shields.io/badge/GHCR-docker_image-blue?logo=docker)](https://github.com/nike38rus/3x-ui-exporter/pkgs/container/3x-ui-exporter)
[![Go Version](https://img.shields.io/github/go-mod/go-version/nike38rus/3x-ui-exporter)](go.mod)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

Lightweight, stateless Prometheus exporter for the **[3x-ui](https://github.com/MHSanaei/3x-ui)** panel and its **Xray core**.

Provides real-time visibility into traffic, multi-node cluster health, client lifecycle & online sessions, Xray memory/GC, balancer routing & fallback states, and Observatory RTT probes.

## Table of Contents

- [Architecture](#architecture)
- [Quick Start](#quick-start)
  - [Docker Compose](#docker-compose)
  - [Systemd Installer](#systemd-installer)
  - [Prometheus Configuration](#prometheus-configuration)
  - [Manual Execution](#manual-execution)
- [Configuration](#configuration)
- [Security: TLS & Authentication](#security-tls--authentication)
- [Metrics Reference](#metrics-reference)
  - [Exporter Diagnostics](#exporter-diagnostics)
  - [Panel, Node Cluster, and Inbound Status](#panel-node-cluster-and-inbound-status)
  - [Traffic Statistics](#traffic-statistics)
  - [Balancers and Routing](#balancers-and-routing)
  - [Observatory and RTT](#observatory-and-rtt)
  - [Xray Go Runtime and Memory](#xray-go-runtime-and-memory)
- [Grafana Dashboard](#grafana-dashboard)
  - [Dashboard Quality Score](#dashboard-quality-score)
- [Technical Principles](#technical-principles)
- [Development](#development)
- [Disclaimer and Maintenance](#disclaimer-and-maintenance)
- [License](#license)

---

## Architecture

Unlike polling exporters, `3x-ui-exporter` is strictly **pull-based and zero-cache**: every Prometheus scrape queries all upstream sources concurrently under `SCRAPE_TIMEOUT` (`< 5 ms` typical). Independent sources continue serving metrics if another source fails (`xui_exporter_scrape_success{source="..."} 0`).

```mermaid
flowchart LR
    Prom["Prometheus\n(/metrics)"] --> Exp["3x-ui-exporter\n(Stateless & Concurrent)"]

    subgraph "Upstream Sources"
        direction TB
        Exp -->|"Parallel HTTP API\n/panel/api/xray/\n/panel/api/server/status\n/panel/api/inbounds/list\n/panel/api/nodes/list\n/panel/api/clients/onlines"| Panel["3x-ui Panel\n(Config, Status & Nodes)"]
        Exp -->|"Single HTTP GET\n/debug/vars"| Expvars["Xray Core Expvars\n(Traffic, Mem/GC, Observatory)"]
        Exp -->|"Concurrent gRPC\nHandlerService\nRoutingService"| Core["Xray Core gRPC\n(Outbounds & Balancers)"]
    end
```

| Source | Protocol & Endpoints | Retrieved Data |
| --- | --- | --- |
| **`api`** | `POST /panel/api/xray/`, `GET /panel/api/server/status`, `GET /panel/api/inbounds/list`, `GET /panel/api/nodes/list`, `POST /panel/api/clients/onlines` | Balancer rules, `metrics.listen` discovery, panel/Xray versions, Xray state, open TCP/UDP sockets, inbound states & DB traffic, cluster node health, client lifecycle counts, online sessions. |
| **`expvars`** | `GET /debug/vars` | Inbound/outbound/client traffic counters, Go runtime memstats/GC, Observatory & burstObservatory probe/RTT metrics (single roundtrip). |
| **`grpc`** | `ListOutbounds`, `GetBalancerInfo` | Live runtime outbounds and active balancer selection / override targets. |
| **`exporter`** | Internal diagnostics | Per-source scrape success, duration, and exporter build version. |

---

## Quick Start

### Docker Compose

Run alongside `x-ui` in its network namespace for loopback-only access without exposing Xray gRPC or expvars ports (`FROM scratch`, non-root `65532:65532`, ~15 MB):

```yaml
services:
  x-ui:
    image: ghcr.io/mhsanaei/3x-ui:latest
    container_name: 3x-ui
    # ...

  exporter:
    image: ghcr.io/nike38rus/3x-ui-exporter:latest
    network_mode: service:x-ui
    depends_on:
      x-ui:
        condition: service_started
        restart: true
    environment:
      XUI_URL: http://127.0.0.1:2053
      XUI_API_TOKEN: ${XUI_API_TOKEN:?Set XUI_API_TOKEN}
      XRAY_API: 127.0.0.1:62789
      XRAY_METRICS_URL: "" # Empty = auto-discover metrics.listen
      LISTEN_ADDRESS: :9108
      SCRAPE_TIMEOUT: 4s
    read_only: true
    cap_drop: [ALL]
    security_opt: [no-new-privileges:true]
    restart: unless-stopped
```

- **Standalone Compose:** `cp .env.example .env && docker compose up -d`
- **All-in-One Stack (Exporter + Prometheus + Grafana):** see [examples/full-monitoring-stack](examples/full-monitoring-stack) (`cd examples/full-monitoring-stack && cp .env.example .env && docker compose up -d`).

### Systemd Installer

For standalone Linux hosts (`amd64` / `arm64`), [install.sh](install.sh) installs the binary to `/usr/local/bin/3x-ui-exporter`, creates `/etc/3x-ui-exporter.env` (`0600`), configures a sandboxed `DynamicUser` systemd unit with automatic TLS file synchronization, and runs a 3-source self-test:

Interactive install:

```sh
curl -sSL https://raw.githubusercontent.com/nike38rus/3x-ui-exporter/main/install.sh | sudo bash
```

Non-interactive install (with optional TLS):

```sh
curl -sSL https://raw.githubusercontent.com/nike38rus/3x-ui-exporter/main/install.sh | \
  sudo bash -s -- -t "your-panel-token" -u "http://127.0.0.1:2053" -C "/root/cert/ip/fullchain.pem" -K "/root/cert/ip/privkey.pem"
```

Update (preserves `/etc/3x-ui-exporter.env`):

```sh
curl -sSL https://raw.githubusercontent.com/nike38rus/3x-ui-exporter/main/install.sh | sudo bash -s update
```

Pin a specific version or install the `edge` build from `main`:

```sh
curl -sSL https://raw.githubusercontent.com/nike38rus/3x-ui-exporter/main/install.sh | sudo bash -s update -v v1.7.5
```

```sh
curl -sSL https://raw.githubusercontent.com/nike38rus/3x-ui-exporter/main/install.sh | sudo bash -s update -v edge
```

Configure TLS + auto-generated Bearer token on an existing install:

```sh
curl -sSL https://raw.githubusercontent.com/nike38rus/3x-ui-exporter/main/install.sh | sudo bash -s config-tls
```

Health check (3-source self-test) and live logs:

```sh
curl -sSL https://raw.githubusercontent.com/nike38rus/3x-ui-exporter/main/install.sh | sudo bash -s status
```

```sh
sudo journalctl -u 3x-ui-exporter -f
```

Uninstall (add `--purge` to also remove `/etc/3x-ui-exporter.env`):

```sh
curl -sSL https://raw.githubusercontent.com/nike38rus/3x-ui-exporter/main/install.sh | sudo bash -s uninstall
```

### Prometheus Configuration

```yaml
scrape_configs:
  # Local HTTP scrape
  - job_name: xui-exporter
    scrape_interval: 5s
    scrape_timeout: 5s
    static_configs:
      - targets: ["127.0.0.1:9108"]

  # Remote HTTPS scrape with Bearer token
  - job_name: xui-vps-remote
    scrape_interval: 5s
    scrape_timeout: 5s
    scheme: https
    bearer_token: "your-secret-bearer-token"
    tls_config:
      ca_file: /etc/prometheus/certs/ca.crt
      # insecure_skip_verify: true # Only for self-signed / IP certs without CA
    static_configs:
      - targets: ["vps-ip-or-domain:9108"]
```

> [!NOTE]
> Keep Prometheus `scrape_timeout` $\ge$ exporter `SCRAPE_TIMEOUT` (e.g. `5s` vs `4s`).

### Manual Execution

```sh
XUI_URL=http://127.0.0.1:2053 XUI_API_TOKEN="your-panel-api-token" ./bin/3x-ui-exporter
```

---

## Configuration

CLI flags take precedence over environment variables.

| CLI Flag | Environment Variable | Default | Description |
| --- | --- | --- | --- |
| `--xui-url` | `XUI_URL` | *Required* | 3x-ui panel base URL, including optional base path (e.g. `http://127.0.0.1:2053`). |
| `--xui-api-token` | `XUI_API_TOKEN` | *Required* | 3x-ui Bearer API token with **Administrator** scope. |
| `--xray-api` | `XRAY_API` | `127.0.0.1:62789` | Xray gRPC host and port (`host:port`). |
| `--xray-metrics-url` | `XRAY_METRICS_URL` | `""` | Xray expvars HTTP base URL. Empty = auto-discover from panel `metrics.listen`. |
| `--listen-address` | `LISTEN_ADDRESS` | `:9108` | Exporter HTTP server bind address. |
| `--scrape-timeout` | `SCRAPE_TIMEOUT` | `4s` | Total deadline per scrape across all upstream sources. |
| `--log-level` | `LOG_LEVEL` | `info` | Log level: `debug`, `info`, `warn`, `error`. |
| `--log-format` | `LOG_FORMAT` | `text` | Log format: `text` or `json`. |
| `--collect-client-stats` | `COLLECT_CLIENT_STATS` | `false` | Export per-client traffic into `xui_client_traffic_bytes_total`. |
| `--xui-insecure-skip-verify` | `XUI_INSECURE_SKIP_VERIFY` | `false` | Skip TLS verification for 3x-ui panel requests (e.g. local `https://127.0.0.1:...` with domain cert). |
| `--web.basic-auth-username` | `WEB_BASIC_AUTH_USERNAME` | `""` | HTTP Basic Auth username. |
| `--web.basic-auth-password` | `WEB_BASIC_AUTH_PASSWORD` | `""` | HTTP Basic Auth password (prefer env var or `-file`). |
| `--web.basic-auth-password-file` | `WEB_BASIC_AUTH_PASSWORD_FILE` | `""` | Path to file with Basic Auth password. |
| `--web.bearer-token` | `WEB_BEARER_TOKEN` | `""` | HTTP Bearer token (`Authorization: Bearer <token>`). |
| `--web.bearer-token-file` | `WEB_BEARER_TOKEN_FILE` | `""` | Path to file with Bearer token. |
| `--web.auth-healthz` | `WEB_AUTH_HEALTHZ` | `false` | Require authentication on `/healthz` (unauthenticated by default for probes). |
| `--web.auth-realm` | `WEB_AUTH_REALM` | `metrics` | `WWW-Authenticate` realm (generic `metrics` by default to avoid fingerprinting). |
| `--web.tls-cert-file` | `WEB_TLS_CERT_FILE` | `""` | Server TLS certificate / chain file (enables HTTPS). |
| `--web.tls-key-file` | `WEB_TLS_KEY_FILE` | `""` | Server TLS private key file (enables HTTPS). |
| `--web.tls-client-ca-file` | `WEB_TLS_CLIENT_CA_FILE` | `""` | Client CA file for Mutual TLS (`RequireAndVerifyClientCert`). |
| `--version` | — | `false` | Print exporter version and exit. |

> [!IMPORTANT]
> The 3x-ui API token must have **Administrator** scope. Restricted scopes (such as `monitoring`) lack access to `/panel/api/xray/`, `/panel/api/inbounds/list`, and `/panel/api/nodes/list`, causing `403 Forbidden`.

---

## Security: TLS & Authentication

Built-in HTTPS and auth remove the need for a reverse proxy when scraping over untrusted networks:
- **TLS 1.2+ & AEAD ciphers only** (ECDHE + AES-GCM / ChaCha20-Poly1305; legacy ciphers disabled) with optional **mTLS** (`--web.tls-client-ca-file`).
- **Automatic cert/key reload:** server certificate and key files are checked via SHA-256 on new TLS handshakes (throttled to once per minute); on partial/invalid updates, the previous valid certificate is kept. The installer also supports rotation under systemd without restarting the exporter; see [systemd TLS rotation](examples/security/README.md#systemd-tls-rotation).
- **Constant-time auth & anti-fingerprinting:** SHA-256 + `subtle.ConstantTimeCompare` for Basic/Bearer auth; unauthenticated responses and `/healthz` never reveal 3x-ui/Xray identity.
- **Secret files (`*-file`):** UTF-8 plain text (`0600` recommended), leading/trailing whitespace and `\r`/`\n` trimmed at startup. See [`examples/security/README.md`](examples/security/README.md) for Docker Secrets, Kubernetes Secrets, and systemd `LoadCredential`.

<details>
<summary>CLI, mTLS, and Grafana Alloy examples</summary>

```sh
# HTTPS + mTLS + Bearer Token (via file):
./bin/3x-ui-exporter \
  --web.tls-cert-file=/etc/ssl/certs/server.crt \
  --web.tls-key-file=/etc/ssl/private/server.key \
  --web.tls-client-ca-file=/etc/ssl/certs/client-ca.crt \
  --web.bearer-token-file=/run/secrets/bearer_token

# Basic Auth:
./bin/3x-ui-exporter \
  --web.basic-auth-username="prom-user" \
  --web.basic-auth-password-file=/run/secrets/basic_auth_password
```

```yaml
# prometheus.yml (mTLS):
scrape_configs:
  - job_name: "3x-ui-mtls"
    scheme: https
    static_configs:
      - targets: ["your-server.example.com:9108"]
    tls_config:
      ca_file: /etc/prometheus/certs/server-ca.crt
      cert_file: /etc/prometheus/certs/client.crt
      key_file: /etc/prometheus/certs/client.key
```

```river
// Grafana Alloy:
prometheus.scrape "xui" {
  targets    = [{ __address__ = "your-server.example.com:9108" }]
  forward_to = [prometheus.remote_write.default.receiver]
  scheme     = "https"
  authorization { type = "Bearer", credentials = "super-secret-token" }
  tls_config { ca_file = "/etc/agent/certs/ca.crt" }
}
```

</details>

---

## Metrics Reference

All metrics use the `xui_` prefix. Unavailable or unknown measurements are omitted rather than synthesized as zero.

### Exporter Diagnostics

Emitted on every completed scrape for all three sources (`exporter` internal source).

| Metric | Type | Labels | Description |
| --- | --- | --- | --- |
| `xui_exporter_scrape_success` | Gauge | `source` (`api`, `expvars`, `grpc`) | `1` if source requests succeeded and satisfied contract; `0` on error. |
| `xui_exporter_scrape_duration_seconds` | Gauge | `source` (`api`, `expvars`, `grpc`) | Elapsed wall-clock time spent querying this source. |
| `xui_exporter_build_info` | Gauge | `version` | Always `1`. Exporter build version. |

### Panel, Node Cluster, and Inbound Status

Source: **`api`** (`GET /panel/api/server/status`, `POST /panel/api/clients/onlines`, `GET /panel/api/inbounds/list`, `GET /panel/api/nodes/list`).

| Metric | Type | Labels | Description |
| --- | --- | --- | --- |
| `xui_panel_info` | Gauge | `version` | Always `1`. Panel version. |
| `xui_xray_info` | Gauge | `version` | Always `1`. Xray binary version reported by panel. |
| `xui_xray_state` | Gauge | `state` (`running`, `stop`, `error`) | `1` for active state, `0` for inactive states. |
| `xui_open_sockets` | Gauge | `protocol` (`tcp`, `udp`) | Open network sockets reported by panel environment. |
| `xui_client_online` | Gauge | — | Current active client sessions across the cluster. |
| `xui_client_count` | Gauge | `state` (`active`, `disabled`, `expired`, `depleted`) | Deduplicated configured client accounts by mutually exclusive lifecycle state. |
| `xui_inbound_enabled` | Gauge | `inbound`, `remark`, `node` | `1` if administratively enabled, `0` if disabled (`node="local"` for master). |
| `xui_inbound_bytes_total` | Counter | `inbound`, `remark`, `node`, `direction` (`uplink`, `downlink`) | Cumulative inbound traffic across all nodes from panel DB. |
| `xui_node_online` | Gauge | `node` | `1` if remote node is online by master heartbeat; `0` if offline. |
| `xui_node_online_clients` | Gauge | `node` | Active online clients connected to this node (`local` for master). |
| `xui_node_latency_seconds` | Gauge | `node` | Master-to-node round-trip latency in seconds. |
| `xui_node_xray_state` | Gauge | `node`, `state` (`running`, `stop`, `error`) | Remote node Xray state from heartbeat. |
| `xui_node_cpu_percent` | Gauge | `node` | Remote node CPU utilization percent. |
| `xui_node_memory_percent` | Gauge | `node` | Remote node memory utilization percent. |
| `xui_node_uptime_seconds` | Gauge | `node` | Remote node uptime in seconds. |
| `xui_node_info` | Gauge | `node`, `xray_version`, `panel_version` | Always `1`. Remote node software versions. |

> [!NOTE]
> `xui_client_count` states are mutually exclusive and deduplicated across inbounds: `disabled` (`enable: false`), `expired` (`expiryTime <= now`), `depleted` (`up + down >= total`), or `active`.

### Traffic Statistics

Source: **`expvars`** (`stats.inbound`, `stats.outbound`, and optional `stats.user`). Use `rate()` or `increase()` for throughput.

| Metric | Type | Labels | Description |
| --- | --- | --- | --- |
| `xui_inbound_traffic_bytes_total` | Counter | `inbound`, `direction` (`uplink`, `downlink`) | Cumulative bytes traversing the inbound handler. |
| `xui_outbound_traffic_bytes_total` | Counter | `outbound`, `direction` (`uplink`, `downlink`) | Cumulative bytes traversing the outbound handler. |
| `xui_client_traffic_bytes_total` | Counter | `client`, `direction` (`uplink`, `downlink`) | Cumulative bytes per client (requires `--collect-client-stats`). |

### Balancers and Routing

Derived from **`api`** routing config, **`grpc`** `RoutingService`, and **`expvars`** Observatory probes.

| Metric | Type | Labels | Description |
| --- | --- | --- | --- |
| `xui_balancer_health` | Gauge | `balancer` | Egress health: `0` = down (no route, blackhole, or active target probe failed), `1` = blind (active target unmonitored), `2` = up (active target probe alive). |
| `xui_balancer_state` | Gauge | `balancer` | Routing state: `0` = unavailable, `1` = fallback, `2` = primary, `3` = override. |
| `xui_balancer_outbound_selected` | Gauge | `balancer`, `outbound`, `role` (`primary`, `fallback`, `override`) | `1` if selected/active; `0` if inactive. `primary` = selector candidates; `fallback` = `1` when primary is empty and no override is active; `override` = `1` when runtime override is active. |
| `xui_balancer_outbound_available` | Gauge | `balancer` | `1` if balancer resolves to an available runtime outbound (structural check). |

### Observatory and RTT

Source: **`expvars`** (`observatory`). Supports ordinary Observatory and HealthPing `burstObservatory`.

| Metric | Type | Labels | Description |
| --- | --- | --- | --- |
| `xui_observatory_outbound_alive` | Gauge | `outbound` | `1` = alive, `0` = unreachable. |
| `xui_observatory_outbound_delay_seconds` | Gauge | `outbound` | Delay in seconds: latest probe (ordinary) or window average (burst). Omitted if not alive. |
| `xui_observatory_outbound_rtt_mean_seconds` | Gauge | `outbound` | Mean RTT across the burst window in seconds. |
| `xui_observatory_outbound_rtt_min_seconds` | Gauge | `outbound` | Minimum RTT in the burst window in seconds. |
| `xui_observatory_outbound_rtt_max_seconds` | Gauge | `outbound` | Maximum RTT in the burst window in seconds. |
| `xui_observatory_outbound_rtt_deviation_seconds` | Gauge | `outbound` | RTT deviation in the burst window in seconds. |
| `xui_observatory_outbound_probe_samples` | Gauge | `outbound` | Total probes in the current burst window. |
| `xui_observatory_outbound_probe_failed_samples` | Gauge | `outbound` | Failed probes in the current burst window. |

### Xray Go Runtime and Memory

Source: **`expvars`** (`memstats`). Measures the proxied Xray core process, not the exporter.

| Metric | Type | Description |
| --- | --- | --- |
| `xui_xray_memory_alloc_bytes` | Gauge | Heap bytes currently in use (`Alloc`). |
| `xui_xray_memory_sys_bytes` | Gauge | Total bytes obtained from OS (`Sys`). |
| `xui_xray_memory_alloc_bytes_total` | Counter | Cumulative heap bytes allocated (`TotalAlloc`). |
| `xui_xray_memory_mallocs_total` | Counter | Cumulative allocated heap objects. |
| `xui_xray_memory_frees_total` | Counter | Cumulative freed heap objects. |
| `xui_xray_memory_live_objects` | Gauge | Current live heap objects. |
| `xui_xray_gc_cycles_total` | Counter | Completed GC cycles. |
| `xui_xray_gc_pause_seconds_total` | Counter | Cumulative GC stop-the-world pause duration in seconds. |

---

## Grafana Dashboard

- **`grafana-3x-ui.v2.json`**: Grafana resource schema v2 (recommended, Grafana 11+).
- **`grafana-3x-ui.classic.json`**: Classic format (deprecated; will be dropped in a future major release).

![Dashboard Overview](docs/images/overview.png)

<details>
<summary>Click to view detailed section screenshots</summary>

- **Clients:** ![Clients](docs/images/clients.png)
- **Inbounds:** ![Inbounds](docs/images/inbounds.png)
- **Outbounds:** ![Outbounds](docs/images/outbounds.png)
- **Balancers & Observatory:** ![Balancers & Observatory](docs/images/balancers.png)
- **Connected Nodes:** ![Connected Nodes](docs/images/nodes.png)
- **Xray Runtime:** ![Xray Runtime](docs/images/xray.png)
- **Exporter Diagnostics:** ![Exporter Diagnostics](docs/images/exporter.png)

</details>

### Dashboard Quality Score

The dashboard computes an outbound **Quality Score** (`0–100`) over `$__range` as a **weighted geometric mean** (so if any component collapses to `0`, the overall score drops to `0`):

$$\text{Quality} = 100 \cdot \left(\frac{R}{100}\right)^{0.50} \cdot \left(\frac{S}{100}\right)^{0.30} \cdot \left(\frac{L}{100}\right)^{0.20}$$

1. **Reliability ($R$, 50%):** $R = 100 \cdot e^{-10 \cdot f}$, where $f = \frac{\text{sum\_over\_time}(\text{failed\_samples})}{\text{sum\_over\_time}(\text{probe\_samples})}$. (0% loss $\rightarrow$ 100, 5% $\rightarrow$ ~60, 10% $\rightarrow$ ~37).
   - *Window semantics:* `burstObservatory` exports sliding-window probe counts as gauges, so `sum_over_time(failed) / sum_over_time(total)` weights each scraped snapshot by its sample count and scrape frequency across overlapping windows rather than counting distinct probes.
2. **RTT Stability ($S$, 30%):** $S = 100 \cdot e^{-2 \cdot (P_{95} - P_{50})}$ using `quantile_over_time` on `xui_observatory_outbound_rtt_mean_seconds`.
   - *Window semantics:* Measures cross-window latency shifts between window-mean RTT snapshots; intra-window jitter is tracked separately by `xui_observatory_outbound_rtt_deviation_seconds`.
3. **Latency ($L$, 20%):** $L = \text{clamp}(130 - 100 \cdot P_{50}, 0, 100)$ ($\le 300\text{ ms} \rightarrow 100$, linear drop to $0$ at $\ge 1.3\text{ s}$).

| Score | Rating | Meaning |
| --- | --- | --- |
| **90 – 100** | 🟢 Excellent | Zero loss, stable latency, fast response. |
| **70 – 89** | 🟡 Good | Reliable with minor jitter or moderate latency. |
| **40 – 69** | 🟠 Degraded | Noticeable packet loss or latency spikes. |
| **0 – 39** | 🔴 Critical | High failure rate or extreme lag; check fallback/route. |

---

## Technical Principles

- **Endpoint Discovery:** When `XRAY_METRICS_URL` is empty, `metrics.listen` is read from panel settings on every scrape (`0.0.0.0:PORT` / `:PORT` $\rightarrow$ `http://127.0.0.1:PORT`, `[::]:PORT` $\rightarrow$ `http://[::1]:PORT`). No port guessing or address caching; failure marks `source="expvars"` as `0`.
- **Balancer Strategy Semantics:**

  | Strategy | Primary Selection | Configured Fallback | Override Activity |
  | --- | --- | --- | --- |
  | **leastLoad** | Supported | Supported | Supported |
  | **leastPing** | Supported by API / Tests | Supported | Supported |
  | **random** / **roundRobin** | Omitted *(unknown)* | Omitted *(unknown)* | Supported |

  Xray's `GetBalancerInfo` exposes candidate pools rather than per-connection choices for `random` and `roundRobin`, so primary/fallback selection is omitted unless an override is active.
- **Fault Isolation & Request Budget:** Strict `SCRAPE_TIMEOUT` deadline; collection time is bounded by $\max(T_{api}, T_{expvars}, T_{grpc})$. Normal scrape budget: 5 panel API requests + 1 `/debug/vars` GET + 1 `ListOutbounds` gRPC + $N$ parallel `GetBalancerInfo` calls ($N$ = configured balancers).

---

## Development

Requires Go 1.27+ (`testing/synctest`).

```sh
make download                   # Prepare build cache and download modules
make test                       # Installer checks, uncached Go race tests, and go vet
make build                      # Native binary -> bin/3x-ui-exporter
make linux                      # Static Linux binaries (amd64, arm64)
make licenses                   # Refresh THIRD_PARTY_NOTICES.md
make release VERSION=v1.7.5     # Package release archives + checksums
```

---

## Disclaimer and Maintenance

This project was developed for personal infrastructure and is provided as-is, without any maintenance contract, SLA, or warranty of ongoing support. Issues and pull requests are welcome on a best-effort basis.

## License

- Exporter code: [MIT License](LICENSE).
- Linked Xray components: [MPL-2.0](https://github.com/XTLS/Xray-core).
- Third-party dependencies: see [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) and [third_party_licenses/](third_party_licenses/).
