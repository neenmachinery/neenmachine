# neenmachine

## layout

- `core/`: shared python package (`nm_core`).
- `platform/`: planned gateway and process supervision tooling.
- `services/<name>/`: one directory per service, with a `service.toml` manifest.
- `bin/nm`: planned platform cli.

## architecture

one platform, many services: one surface for pipelines and tools, not a separate host or gateway for each.

- planned: each service runs as a native FastAPI process under launchd. Caddy routes requests by path using config generated from service manifests. Tailscale Serve sits in front, reachable only on the tailnet. do not enable public exposure without approval.
- planned: shared core provides config and secrets, per-service SQLite, scheduling, logs, health checks, notifications, and shared CSS.
- planned: use `nm new <name>`, `nm up`, `nm status`, and `nm logs <name>` to manage services. small models load on demand and unload when idle to fit within 16 GB of ram. no local llms.

## add a service

`nm new <name>` will scaffold `services/<name>/` in a later slice. its `service.toml` will describe:

- `name`: unique service name.
- `route`: url path for the service, such as `/tts`.
- `port`: local port for the service process.
- `schedule`: optional run schedule for background work.
- `public`: boolean flag, default `false`. do not set it to `true` without approval from the orchestrator.

## checks and git

```sh
uv sync --locked
uv run ruff check .
uv run ruff format --check .
uv run pytest
```

the root project depends on `neenmachine-core` from the workspace, so `uv sync --locked` installs it. the pytest smoke test checks that `nm_core` imports.

ci runs on GitHub Actions on ubuntu only. open prs against `dev`; never push directly to `dev` or `main`.

never commit secrets, phone numbers, Apple IDs, home addresses, location data, or Tailscale hostnames or IP addresses. keep local values in gitignored `.env` or `secrets/`.
