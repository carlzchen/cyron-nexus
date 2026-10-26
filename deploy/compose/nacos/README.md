# Nacos (ops profile)

Configuration centre for degradation levels, model routes, rule thresholds and rate limits (M3). This task only
delivers the service; Prometheus/Grafana live in the separate T90 overlay
(`deploy/compose/observability.compose.yml`).

## Start

```bash
make up PROFILES="core ops"
open http://127.0.0.1:8848/nacos/       # console
```

- Image is pinned to Nacos 2.4 (`nacos/nacos-server:v2.4.3`).
- `MODE=standalone`, embedded Derby storage (`nacos-data` volume). No external database or Nacos config file is
  required for the first boot.
- Auth is disabled for this dev server; the namespace is `public`.
- Only `127.0.0.1:8848` is published. Services reach it over the compose `backend` network as
  `http://nacos:8848`; gRPC ports 9848/9849 stay private.

## First boot / degradation default L0

Nacos starts empty. `nexus_common.degrade.current_level()` returns the maximum of the Redis keys
`degrade:level` and `degrade:level:<org>`, with `default=0`; an empty Nacos therefore means **L0** (no
degradation), not an error. Publish `degrade:level` only when a level is actually wanted.

## With the T90 observability overlay

```bash
docker compose --env-file .env \
  -f deploy/compose/docker-compose.yml \
  -f deploy/compose/observability.compose.yml \
  --profile ops up -d
```

`nacos`, `prometheus` and `grafana` have distinct service names and all join the same `backend` network.
