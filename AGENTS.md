# neenmachine

## layout

- `core/`: shared python package (`nm_core`).
- `platform/`: planned gateway and process supervision tooling.
- `services/<name>/`: one directory per service, with a `service.toml` manifest. it is a workspace member listed in the root `dependencies` with a workspace source.
- `services/dashboard/`: the `/` page on port 8100. it lists every discovered service with its health (`GET <route>/healthz` on loopback, 1 s timeout) and its schedule (last run read-only from the service's `schedule_runs` table, next run from the cron). `/api/services` returns the same data as JSON.
- `bin/nm`: planned platform cli.

## architecture

one platform, many services: one surface for pipelines and tools, not a separate host or gateway for each.

- planned: each service runs as a native FastAPI process under launchd. Caddy routes requests by path using config generated from service manifests. every service and the dashboard bind only to `127.0.0.1`. Caddy is the only gateway listener behind Tailscale Serve; it is reachable only on the tailnet. do not enable public exposure without approval.
- shared core provides manifest validation, config and secrets, per-service SQLite, in-process scheduling, JSON logs, log-only notifications, and a shared HTML base and stylesheet. health checks are planned.
- planned: use `nm new <name>`, `nm up`, `nm status`, and `nm logs <name>` to manage services. small models load on demand and unload when idle to fit within 16 GB of ram. no local llms.

## add a service

`nm new <name>` will scaffold services in a later slice. `nm_core.manifest.discover(repo_root)` reads `services/*/service.toml` in path order. use this format:

```toml
name = "digest"
route = "/digest"
port = 8123
host = "127.0.0.1"
public = false

[[schedule]]
name = "morning"
cron = "0 8 * * *"
target = "digest.jobs:send"
```

- `name`, `route`, and `port` are required and must each be unique across discovered services. `name` uses lowercase ASCII letters and digits, with single hyphens allowed between groups. it must match the service directory name. the manifest's `directory` field is the path to that directory.
- `route` is an absolute path with one or more slash-separated segments containing ASCII letters, digits, underscores, dots or hyphens. no `.` or `..` segments, trailing slash, or empty segments. only the `dashboard` service in `services/dashboard/` may use `/`.
- `port` is an integer from 1 to 65535. `host` is optional, defaults to `127.0.0.1`, and can only be `127.0.0.1`.
- `public` is an optional boolean, default `false`. do not set it to `true` without approval from the orchestrator.
- `schedule` defaults to empty. repeat `[[schedule]]` for each job. all three keys are required: `name` is a non-blank string unique within the service; `cron` is a numeric five-field expression (minute, hour, day of month, month, day of week) evaluated in the host's local time zone by default. set `NM_TZ` to an IANA time zone to override it. `target` is `module:function`, with dotted module names allowed. the function must be synchronous and callable without arguments.
- cron fields support numbers, `*`, lists, ranges and steps. sunday is `0` or `7`. if both day fields are restricted, either can match. during a clock change, skipped times move to the first valid minute, and repeated wall-clock minutes run only on their first occurrence (`fold=0`). unknown manifest keys are rejected.

each service app serves pages under its full route prefix, as `mount_ui` does. Caddy does not strip the prefix. each app exposes `GET <route>/healthz` with a 200 JSON response (the dashboard uses `GET /healthz`).

## checks and git

```sh
uv sync --locked
uv run ruff check .
uv run ruff format --check .
uv run pytest
```

the root project depends on `neenmachine-core` from the workspace, so `uv sync --locked` installs it. pytest checks that `nm_core` imports and covers manifest and cron parsing.

ci runs on GitHub Actions on ubuntu only. open prs against `dev`; never push directly to `dev` or `main`.

never commit secrets, phone numbers, Apple IDs, home addresses, location data, or Tailscale hostnames or IP addresses. do not use `sudo` or change system settings. keep local values in gitignored `.env` or `secrets/`.
