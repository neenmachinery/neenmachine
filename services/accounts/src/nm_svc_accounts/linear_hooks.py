"""Linear webhooks for each Linear connection (NM-304 S11): created and kept by API.

Linear lets a workspace admin's key make webhooks. A reconcile (every 15 min, after
an import, and at start) makes one hook with `allPublicTeams` (every public team,
including later ones) and one hook per other team the key sees (private or
restricted). Every hook points
at the public `/webhooks/linear` URL and is signed with the connection's one webhook
secret (made and sealed by accounts). A hook is ours exactly when its URL is that
URL or its id is one we stored; no other hook is changed or deleted. A disabled hook (Linear
disables one after failed deliveries), other resource types, or a secret set before
a rotation is updated; ours twice on one target keeps one; ours on a target no
longer wanted (a private team made public or deleted) is deleted.

A key whose user is not an admin cannot read or make webhooks: the connection keeps
working (the poll reads every team) and its webhook state is `needs_admin`.

Each delivery only wakes activity's poll, so the hooks ask for the resource types
the poll stores. Logs carry counts and fixed text only.
"""

from __future__ import annotations

import logging
import os
import threading

from nm_core.webhooks import public_url

from . import linear, store
from .background import Coalesced
from .linear import Api, ApiError

_LOG = logging.getLogger("nm_core.accounts.linear_hooks")
PATH = "/webhooks/linear"
# What activity's Linear poll stores: issue changes and comments.
RESOURCE_TYPES = ("Comment", "Issue")
PUBLIC = (
    "public"  # the target of the allPublicTeams hook; a private team is "team:<id>"
)
LABEL = "neenmachine activity"

_ADMIN = "query AccountsHooksViewer { viewer { admin } }"
_TEAMS = """
query AccountsHooksTeams($after: String) {
    teams(first: 250, after: $after) {
        nodes { id key visibility }
        pageInfo { hasNextPage endCursor }
    }
}
"""
_WEBHOOKS = """
query AccountsHooks($after: String) {
    webhooks(first: 250, after: $after) {
        nodes { id url enabled allPublicTeams resourceTypes team { id } }
        pageInfo { hasNextPage endCursor }
    }
}
"""
_CREATE = """
mutation AccountsHookCreate($input: WebhookCreateInput!) {
    webhookCreate(input: $input) { success webhook { id } }
}
"""
_UPDATE = """
mutation AccountsHookUpdate($id: String!, $input: WebhookUpdateInput!) {
    webhookUpdate(id: $id, input: $input) { success }
}
"""
_DELETE = """
mutation AccountsHookDelete($id: String!) { webhookDelete(id: $id) { success } }
"""


def _target(hook: dict) -> str | None:
    if hook.get("allPublicTeams") is True:
        return PUBLIC
    team = hook.get("team")
    team_id = team.get("id") if isinstance(team, dict) else None
    return f"team:{team_id}" if isinstance(team_id, str) and team_id else None


def _drifted(hook: dict) -> bool:
    types = hook.get("resourceTypes")
    return hook.get("enabled") is not True or (
        sorted(map(str, types)) if isinstance(types, list) else None
    ) != list(RESOURCE_TYPES)


def _succeeded(data: dict, field: str) -> dict:
    result = data.get(field)
    if not isinstance(result, dict) or result.get("success") is not True:
        raise ApiError(200)
    return result


def _delete(api: Api, hook_id: str) -> None:
    _succeeded(api.query(_DELETE, id=hook_id), "webhookDelete")


def _private_teams(api: Api) -> dict[str, str]:
    """Team id -> key for every team the key sees that `allPublicTeams` does not
    cover (visibility `private` or `restricted`)."""
    teams = {}
    for team in api.nodes(_TEAMS, "teams"):
        if team.get("visibility") != "public" and isinstance(team.get("id"), str):
            teams[team["id"]] = str(team.get("key") or "")
    return teams


def reconcile(key: bytes, connection: store.Connection) -> dict:
    """Bring one connection's hooks to the wanted set; return and store the summary
    (metadata only: state, whether the public hook exists, hooked private teams,
    the error count)."""
    summary: dict = {"reconciled_at": store.now(), "public": False, "teams": []}
    try:
        url = public_url(PATH, os.environ)
    except ValueError:
        # No public origin configured: nothing to point a hook at; the poll covers all.
        store.set_webhooks(connection.id, summary | {"state": "no_public_url"})
        return summary | {"state": "no_public_url"}
    api = Api(store.open_secret(key, connection, linear.KIND))
    try:
        viewer = api.query(_ADMIN).get("viewer")
        if not isinstance(viewer, dict) or viewer.get("admin") is not True:
            summary |= {"state": "needs_admin"}
            store.set_webhooks(connection.id, summary)
            return summary
        private = _private_teams(api)
        hooks = api.nodes(_WEBHOOKS, "webhooks")
    except ApiError as error:
        summary |= {"state": "unauthorized" if error.status in (400, 401) else "error"}
        store.set_webhooks(connection.id, summary)
        return summary

    secret = store.webhook_secret(key, connection)
    fingerprint = store.fingerprint(secret)
    old = {row["target"]: row for row in store.hooks(connection.id)}
    stored = {str(row["hook_id"]) for row in old.values()}
    wanted = [PUBLIC, *(f"team:{team_id}" for team_id in sorted(private))]
    ours: dict[str, list[dict]] = {}
    errors = 0
    for hook in hooks:
        if not isinstance(hook.get("id"), str) or (
            hook["id"] not in stored and hook.get("url") != url
        ):
            continue  # not ours: never touched
        target = _target(hook)
        if target in wanted:
            ours.setdefault(target, []).append(hook)
            continue
        try:  # ours on a target no longer wanted
            _delete(api, hook["id"])
        except ApiError:
            errors += 1
    started = store.now()
    rows = []
    for target in wanted:
        found = ours.get(target, [])
        try:
            previous = old.get(target)
            # The stored one first, so a duplicate (a lost create reply) goes.
            found.sort(
                key=lambda hook: (
                    previous is None or hook["id"] != str(previous["hook_id"])
                )
            )
            for extra in found[1:]:
                _delete(api, extra["id"])
            if found:
                hook_id = found[0]["id"]
                stale = (
                    previous is None or previous["secret_fingerprint"] != fingerprint
                )
                if (
                    stale
                    or str(previous["hook_id"]) != hook_id
                    or found[0].get("url") != url
                    or _drifted(found[0])
                ):
                    update = {
                        "url": url,
                        "enabled": True,
                        "resourceTypes": list(RESOURCE_TYPES),
                        "secret": secret,
                    }
                    _succeeded(
                        api.query(_UPDATE, id=hook_id, input=update), "webhookUpdate"
                    )
            else:
                scope = (
                    {"allPublicTeams": True}
                    if target == PUBLIC
                    else {"teamId": target.removeprefix("team:")}
                )
                create = scope | {
                    "url": url,
                    "label": LABEL,
                    "enabled": True,
                    "resourceTypes": list(RESOURCE_TYPES),
                    "secret": secret,
                }
                made = _succeeded(api.query(_CREATE, input=create), "webhookCreate")
                hook_id = (made.get("webhook") or {}).get("id")
                if not isinstance(hook_id, str):
                    raise ApiError(200)
        except ApiError:
            errors += 1
            if target in old:  # keep what we know of a hook we could not fix
                rows.append(old[target] | {"state": "error"})
            continue
        rows.append(
            {
                "target": target,
                "hook_id": hook_id,
                "secret_fingerprint": fingerprint,
                "state": "ok",
                "last_delivery_at": None,
                "reconciled_at": started,
            }
        )
    store.replace_hooks(connection.id, rows)
    hooked = {row["target"] for row in rows if row["state"] == "ok"}
    summary |= {
        "state": "ok" if not errors else "partial",
        "public": PUBLIC in hooked,
        "teams": sorted(
            private[team_id]
            for team_id in private
            if f"team:{team_id}" in hooked and private[team_id]
        ),
        "errors": errors,
    }
    store.set_webhooks(connection.id, summary)
    _LOG.info(
        "linear hooks reconciled: public=%s private=%d errors=%d",
        summary["public"],
        len(summary["teams"]),
        errors,
    )
    return summary


def remove(key: bytes, connection: store.Connection) -> None:
    """Delete every hook this connection made (on disconnect); best effort. Run
    under `run_lock`, so no reconcile makes a hook while this deletes them."""
    rows = store.hooks(connection.id)
    if not rows:
        return
    api = Api(store.open_secret(key, connection, linear.KIND))
    failed = 0
    for row in rows:
        try:
            _delete(api, str(row["hook_id"]))
        except ApiError:
            failed += 1
    if failed:
        _LOG.warning("linear hooks: %d could not be deleted on disconnect", failed)


run_lock = threading.Lock()


def reconcile_all(key: bytes | None) -> None:
    """Every connected Linear connection, one reconcile at a time."""
    if key is None:
        return
    with run_lock:
        for connection in store.connections_of("linear"):
            try:
                reconcile(key, connection)
            except Exception as exc:  # noqa: BLE001 - one connection never stops the rest
                _LOG.error("linear hooks reconcile failed: %s", type(exc).__name__)


_background = Coalesced("linear-hooks")


def request(vault) -> None:
    """Run `reconcile_all` soon on a background thread (after an import, at start)."""
    _background.request(lambda: reconcile_all(vault.key))
