# relay node kit

Sets up one zeta resident relay node on a personal Mac. The node is a zeta
resident session with its own zeta home and account store, a root with no
ceiling that trusts exactly one sender (the hosted agent's relay address), and
the user LaunchAgent `dev.nmnode.resident`. Never enroll a work machine.

`node.py` runs on the stock `/usr/bin/python3` (3.9+), stdlib only, and talks to
zeta only through its CLI and the `zeta serve` socket. Each subcommand prints one
check line; none prints an address, a machine id, a session id, or a token. Ids
stay in `~/.nm-node/node.json` (mode 0600).

```text
preflight -> install -> init --roots <dirs> -> login -> enroll -> setup --sender <hosted-addr> -> start -> status
                                                                   senders --sender <hosted-addr>   (new hosted address, same root)
stop (bootout + disable)   update <sha> (new kit + upgrade)   uninstall [--purge]
```

`senders` needs the node job stopped first (`stop`). Its `resume` can start an
inbox turn on the root, so it polls the root for about 300 s until it is idle
before it changes the sender. On that timeout (exit 5) or a pending approval
(exit 4, never approved) it changes nothing; run it again later.

## steps (in Terminal, in the GUI session of the personal Mac)

| # | step | check line |
| --- | --- | --- |
| 1 | `mkdir -m 700 ~/.nm-node && git clone https://github.com/neenmachinery/neenmachine ~/.nm-node/machine`, then `git -C ~/.nm-node/machine checkout --detach <deployed-sha>` | |
| 2 | `K=~/.nm-node/machine/services/agent/node/node.py; /usr/bin/python3 $K preflight` | `preflight ok` |
| 3 | `/usr/bin/python3 $K install` | `install ok zeta=<sha9>` |
| 4 | `/usr/bin/python3 $K init --provider claude --roots "$HOME"` (add `--keep-in-backups` to skip the Time Machine exclusion) | `init ok epoch=<n> roots=<n>` |
| 5 | `/usr/bin/python3 $K login` (finish the sign-in in this Mac's browser) | `login ok provider=<provider>` |
| 6 | create an enrollment token in `/relay`, then `/usr/bin/python3 $K enroll --slug <slug> --server <gateway-origin>` and paste the token at the hidden prompt | `enrolled` |
| 7 | `/usr/bin/python3 $K setup --sender <hosted-addr>` | `relay=live senders=1 assignment_limit=null token_limit=null` |
| 8 | `/usr/bin/python3 $K start`, then `/usr/bin/python3 $K status` | `launchd=running state=ready relay=live provider=unknown assignment_limit=null token_limit=null used=0 deferred=0` |

the resident needs a few seconds after `start`; run `status` again if it shows `state=starting`.
`status` exits 1 when the job is not running, the provider is `degraded`, the
root has a ceiling, or `deferred` is above 0. `launchd=structural` means zeta
exits at start (65-70): run `stop` and report.

## shared MCP gateway (hub)

Optional, after `setup`: give the resident every tool of the gateway's `/mcp`
servers (the default full grant) as one zeta server `hub`.

| # | step | check line |
| --- | --- | --- |
| 1 | on `/mcp`, create a client for this machine and copy its enrollment code | |
| 2 | `/usr/bin/python3 $K hub --server <gateway-origin>` and paste the code at the hidden prompt (`--name` defaults to the relay slug) | `hub=ok tools=<n>` |
| 3 | `/usr/bin/python3 $K status` | `... hub=ok tools=<n>` |

`hub` saves `HUB_KEY=<key>` in `~/.nm-node/hub.env` (0600), runs
`zeta mcp add hub --scope user --url <origin>/mcp/api/mcp --header 'Authorization=Bearer ${HUB_KEY}'`,
and renders the LaunchAgent so it runs `node.py run-env ~/.nm-node/hub.env -- zeta resident run ...`:
the key is never in the plist, an argument, or output. a loaded job restarts
to get it. `status` adds `hub=ok tools=<n> | unauthorized | unreachable | absent`
and fails on `unauthorized` (revoked key: get a new code and run `hub` again).
`hub --remove` removes the server, deletes `hub.env`, and renders the job
without it; revoke the client on `/mcp` to end it at once.

## stop and teardown

- at once: revoke the machine in `/relay`. a new token and `enroll` undo it.
- on the Mac: `node.py stop` unloads and disables the job; it stays off across
  logins until `node.py start`.
- on the hosted side: unset `NM_AGENT_NODES` and run `bin/nm up agent`.
- remove: `node.py uninstall` (add `--purge` to delete `~/.nm-node`). `logout`
  deletes local credential files only; revoke the provider session in the
  provider's account settings.

## upgrade

`/usr/bin/python3 $K update <deployed-sha>` (a full 40-hex sha). it refuses a
checkout `~/.nm-node/machine` with local changes (tracked or untracked, not
ignored) before it fetches, then fetches `origin`, checks out that commit, and
runs `upgrade` from the new `node.py`: it builds the zeta release when
`zeta.rev` changed, stops the job, backs up and advances the home epoch when
needed, switches `current`, renders the rules again from the new
`node_rules.md` with the stored roots, starts, and rolls back when `status`
does not pass. check lines: `update checkout=<sha9>`, then `upgrade ok zeta=<sha9>`.

a failed `status` rolls back the zeta runtime (`current`) and the home only. the
kit checkout stays at the new commit and the rendered rules stay new: check out
the previous commit and run `upgrade` again to return to it.

a kit installed before `update` existed moves once by hand:
`git -C ~/.nm-node/machine fetch origin && git -C ~/.nm-node/machine checkout --detach <deployed-sha> && /usr/bin/python3 $K upgrade`.
