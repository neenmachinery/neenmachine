"""Deny-by-default tool contracts. Not wired to MCP until the cutover."""

import hashlib
import json
import re
from dataclasses import dataclass
from enum import StrEnum
from http.client import HTTPConnection, HTTPException
from importlib import import_module
from math import isfinite
from types import MappingProxyType
from typing import Annotated, Literal
from urllib.parse import quote, urlencode, urlsplit

from fastapi.routing import APIRoute, RouteContext, iter_route_contexts
from nm_core.manifest import LOOPBACK
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

from .relay import UpstreamTooLarge, request


class Kind(StrEnum):
    QUERY = "query"
    WRITE = "write"


QUERY, WRITE = Kind.QUERY, Kind.WRITE


@dataclass(frozen=True)
class Route:
    name: str
    kind: Kind
    service: str
    method: str
    path: str
    description: str
    policy: str = "json"
    read_after: str = ""
    reversible: bool = False
    restore: str = ""
    # Only these route query fields are model inputs; other knobs stay server-owned.
    query: str = ""
    variants: tuple[tuple[str, str], ...] = ()
    permanent: bool = False
    undo: str | None = None


# fmt: off
ALLOWLIST = (
    Route("projects.list", QUERY, "tasks", "GET", "/projects", "List projects.", policy="projects", query="q limit offset"),
    Route("project.get", QUERY, "tasks", "GET", "/projects/{key}", "Show a project."),
    Route("arcs.list", QUERY, "tasks", "GET", "/projects/{project_key}/arcs", "List project arcs.", query="q limit offset"),
    Route("arc.get", QUERY, "tasks", "GET", "/arcs/{arc_id}", "Show an arc."),
    Route("tickets.list", QUERY, "tasks", "GET", "/tickets", "List tickets by cursor.", policy="ticket_cursor", query="q limit project status arc cursor"),
    Route("ticket.get", QUERY, "tasks", "GET", "/tickets/{key}", "Show a ticket."),
    Route("ticket.comments", QUERY, "tasks", "GET", "/tickets/{key}/comments", "Read ticket comments.", query="limit offset"),
    Route("docs.list", QUERY, "tasks", "GET", "/projects/{project_key}/docs", "List project docs.", query="q limit offset"),
    Route("doc.get", QUERY, "tasks", "GET", "/docs/{doc_id}", "Show a doc."),
    Route("artifacts.list", QUERY, "artifacts", "GET", "/files", "List artifact metadata.", policy="search", query="q limit offset"),
    Route("artifact.get", QUERY, "artifacts", "GET", "/files/{id}", "Show artifact metadata."),
    Route("artifact.text", QUERY, "artifacts", "GET", "/files/{id}/raw", "Read up to 4096 bytes of text.", policy="range"),
    Route("pages.list", QUERY, "artifacts", "GET", "/pages", "List published pages.", policy="pages", query="q"),
    Route("page.get", QUERY, "artifacts", "GET", "/pages/{id}", "Show page facts."),
    Route("page.versions", QUERY, "artifacts", "GET", "/pages/{id}/versions", "List page versions."),
    Route("boards.list", QUERY, "board", "GET", "/boards", "List boards.", query="limit offset"),
    Route("board.scene", QUERY, "board", "GET", "/boards/{board_id}/scene", "Read a board scene."),
    Route("board.history", QUERY, "board", "GET", "/boards/{board_id}/history", "Read board history.", query="limit before"),
    Route("artifact_trash.list", QUERY, "artifacts", "GET", "/trash", "List recoverable artifacts.", query="q limit offset"),
    Route("relay.addresses", QUERY, "relay", "GET", "/addresses", "List relay addresses.", policy="addresses"),
    Route("relay.inbox", QUERY, "relay", "GET", "/stream", "Read the agent's relay inbox.", policy="inbox"),
    Route("activity.list", QUERY, "activity", "GET", "/events", "List activity events.", policy="activity", query="source kind q limit before"),
    Route("activity.get", QUERY, "activity", "GET", "/events/{id}/detail", "Show activity detail."),
    Route("ticket.comment.create", WRITE, "tasks", "POST", "/tickets/{key}/comments", "Add a ticket comment.", policy="comment", read_after="ticket.comments"),
    Route("ticket.update", WRITE, "tasks", "PATCH", "/tickets/{key}", "Update a ticket at its version.", policy="ticket_patch", read_after="ticket.get"),
    Route("artifact.trash", WRITE, "artifacts", "DELETE", "/files/{id}", "Move an artifact to recoverable trash.", policy="trash", read_after="artifact_trash.list", reversible=True, restore="artifact.restore", variants=(("folders", "/folders/{id}"),)),
    Route("artifact.restore", WRITE, "artifacts", "POST", "/trash/{id}/restore", "Restore a trashed artifact.", read_after="artifact_trash.list", undo="Move the restored item back to trash."),
    Route("board.apply", WRITE, "board", "POST", "/boards/{board_id}/apply", "Apply board operations.", policy="apply", read_after="board.scene", undo="Undo this batch in board history."),
    Route("board.undo", WRITE, "board", "POST", "/boards/{board_id}/operations/{operation_id}/undo", "Undo a board operation.", policy="undo", read_after="board.history"),
    Route("page.publish", WRITE, "artifacts", "POST", "/pages/from-artifact", "Publish from an artifact or folder.", policy="publish", read_after="pages.list", variants=(("folder", "/pages/from-folder"),)),
    Route("page.update", WRITE, "artifacts", "PUT", "/pages/{id}/from-artifact", "Replace a page at its current version.", policy="replace", read_after="page.get", variants=(("folder", "/pages/{id}/from-folder"),)),
    Route("relay.send", WRITE, "relay", "POST", "/send", "Send a relay message.", policy="send", read_after="relay.addresses"),
    Route("ticket.create", WRITE, "tasks", "POST", "/projects/{project_key}/tickets", "Create a ticket in a project.", read_after="ticket.get"),
    Route("arc.create", WRITE, "tasks", "POST", "/projects/{project_key}/arcs", "Create an arc in a project.", read_after="arc.get"),
    Route("doc.create", WRITE, "tasks", "POST", "/projects/{project_key}/docs", "Create a doc in a project.", read_after="doc.get"),
)

# fmt: on

# Relative to each service's fixed /api prefix. Services without profiles cannot register.
PERMANENT = frozenset(
    {
        ("tasks", "/trash/{batch_id}"),
        ("tasks", "/views/{ref:path}"),
        ("artifacts", "/trash/{id}"),
        ("artifacts", "/pages/{id}/versions/{version}"),
        ("artifacts", "/pages/{id}"),
        ("artifacts", "/page-notes/{n}"),
        ("board", "/trash/{board_id}"),
        ("relay", "/admin/enrollment-tokens/{id}"),
        ("relay", "/admin/machines/{id}"),
    }
)

_COMMON = "items id key title name kind type status created_at updated_at version limit offset total next_offset"
PROFILES = MappingProxyType(
    {
        "tasks": frozenset(
            (
                _COMMON
                + " projects arcs tickets docs comments project_key arc_id ticket_id summary description body priority labels archived archived_at next_cursor started_at completed_at"
            ).split()
        ),
        "artifacts": frozenset(
            (
                _COMMON
                + " files folders pages versions entries mime size trash_id current current_version published_at subtitle summary text tags note match snippet at hit series slug position path folder_id parent_id"
            ).split()
        ),
        "board": frozenset(
            (
                _COMMON
                + " boards board scene elements entries records changes result summary text operation_id revision cursor next_before width height x y angle points strokeColor backgroundColor strokeWidth opacity fontSize originalText groupIds isDeleted"
            ).split()
        ),
        "activity": frozenset(
            (
                _COMMON
                + " events event detail source body text content description summary occurred_at next_before"
            ).split()
        ),
        "relay": frozenset(
            (
                _COMMON
                + " addresses address messages body from to in_reply_to next_cursor unread"
            ).split()
        ),
    }
)

_POLICIES = frozenset(
    [
        "json",
        "projects",
        "ticket_cursor",
        "range",
        "search",
        "pages",
        "addresses",
        "inbox",
        "activity",
        "comment",
        "ticket_patch",
        "trash",
        "apply",
        "undo",
        "publish",
        "replace",
        "send",
    ]
)
MAX_BODY = 32_768
MAX_RESULT_TEXT = 24_000


Id = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{1,100}$")]
Version = Annotated[int, Field(ge=1, le=2**63 - 1)]
Text = Annotated[str, Field(min_length=1, max_length=4000)]
Title = Annotated[str, Field(min_length=1, max_length=200)]


class _PolicyInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class _PolicyTarget(_PolicyInput):
    id: Id


class _PolicyArtifactTrash(_PolicyTarget):
    kind: Literal["files", "folders"]


class _PolicyPageSource(_PolicyTarget):
    source: Literal["artifact", "folder"]


class _PolicyPagePublish(_PolicyPageSource):
    title: Title | None = None


class _PolicyPageUpdate(_PolicyPageSource):
    page_id: Id
    version: Version
    note: Annotated[str, Field(min_length=1, max_length=500)] | None = None


class _PolicyDeleteElement(_PolicyTarget):
    op: Literal["delete"]
    if_revision: Version


class _PolicyEditText(_PolicyTarget):
    op: Literal["edit_text"]
    if_revision: Version
    text: Text


class _PolicyRestyle(_PolicyTarget):
    op: Literal["restyle"]
    if_revision: Version
    role: Literal["heading", "primary", "note", "decision", "risk", "muted"]


class _PolicyBoardApply(_PolicyTarget):
    operations: Annotated[
        list[_PolicyDeleteElement | _PolicyEditText | _PolicyRestyle],
        Field(min_length=1, max_length=8),
    ]


class _PolicyBoardUndo(_PolicyTarget):
    operation_id: Id


class _PolicyRelaySend(_PolicyInput):
    to: Annotated[
        str,
        Field(pattern=r"^[a-z0-9-]{1,32}/[A-Za-z0-9_.-]{1,128}/[A-Za-z0-9_-]{1,32}$"),
    ]
    kind: Literal["bug_report", "change_request", "question", "info", "reply"]
    title: Title
    body: Text
    in_reply_to: Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")] | None = None


_MODELS = MappingProxyType(
    {
        "trash": _PolicyArtifactTrash,
        "apply": _PolicyBoardApply,
        "undo": _PolicyBoardUndo,
        "publish": _PolicyPagePublish,
        "replace": _PolicyPageUpdate,
        "send": _PolicyRelaySend,
    }
)


def _routes(service):
    module = import_module(f"nm_svc_{service}.app")
    # Artifacts' ASGI entry point dispatches to this FastAPI app.
    app = module.api if service == "artifacts" else module.app
    return tuple(
        r
        for r in iter_route_contexts(app.routes)
        if isinstance(r.original_route, APIRoute)
    )


class RegistryError(ValueError):
    def __init__(self, code, name=None, issues=()):
        super().__init__(code)
        self.code = code
        self.name = name
        self.issues = issues


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate JSON key")
    return result


def _check_json(value, depth=0):
    if depth > 32:
        raise ValueError("JSON nesting")
    if type(value) is dict:
        for k, v in value.items():
            if type(k) is not str:
                raise ValueError("JSON key")
            k.encode()
            _check_json(v, depth + 1)
    elif type(value) is list:
        for item in value:
            _check_json(item, depth + 1)
    elif type(value) is str:
        value.encode()
    elif type(value) is float:
        if not isfinite(value):
            raise ValueError("non-finite JSON value")
    elif value is not None and type(value) not in (bool, int):
        raise ValueError("not JSON")


def decode_params(raw: str | bytes):
    """Decode raw JSON without losing duplicate keys; decoded dicts cannot carry them."""
    try:
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8")
        value = json.loads(raw, object_pairs_hook=_unique)
        _check_json(value)
        if type(value) is not dict:
            raise ValueError("expected object")
        return value
    except ValueError, RecursionError, TypeError:
        raise RegistryError("invalid_params") from None


_ID = TypeAdapter(Id)
_LIMIT = TypeAdapter(Annotated[int, Field(ge=1, le=30)])
_OFFSET = TypeAdapter(Annotated[int, Field(ge=0, le=2**31 - 1)])
_SEARCH = TypeAdapter(Annotated[str, Field(max_length=200)])
_PROJECT = TypeAdapter(Annotated[str, Field(pattern=r"^[A-Za-z][A-Za-z0-9]{1,9}$")])
_OVERRIDES = {"q": _SEARCH, "limit": _LIMIT, "offset": _OFFSET}
_TICKET_FILTERS = {
    "cursor": TypeAdapter(Annotated[str, Field(max_length=1024)]),
    "project": _PROJECT,
    "status": TypeAdapter(
        Annotated[
            str,
            Field(
                max_length=100,
                pattern=r"^(backlog|todo|in_progress|done|canceled)(,(backlog|todo|in_progress|done|canceled))*$",
            ),
        ]
    ),
    "arc": TypeAdapter(Annotated[str, Field(pattern=r"^([0-9a-f]{32}|none)$")]),
}
_RESERVED = frozenset(
    [
        "method",
        "url",
        "path",
        "headers",
        "author",
        "authorization",
        "x-neenmachine-author",
        "tailscale-user-login",
    ]
)


def _field_schema(field):
    # Use FastAPI's Pydantic adapter for both the schema and strict JSON input.
    return field._type_adapter.json_schema()


def _close(schema):
    if isinstance(schema, dict):
        if "properties" in schema:
            schema["additionalProperties"] = False
        for v in schema.values():
            _close(v)
    elif isinstance(schema, list):
        for v in schema:
            _close(v)


def _schema(properties, required, defs):
    schema = {
        "type": "object",
        "properties": properties,
        "required": sorted(required),
        "additionalProperties": False,
    }
    if defs:
        schema["$defs"] = defs
    _close(schema)
    return schema


def _split_schema(schema):
    if schema.get("type") != "object" or "properties" not in schema:
        raise ValueError("unsupported body shape")
    return (
        schema["properties"],
        set(schema.get("required", ())),
        schema.get("$defs", {}),
    )


def _body_type(route):
    fields = route.dependant.body_params
    field = route.body_field
    if field is None:
        return None
    model = field.field_info.annotation
    if (
        len(fields) != 1
        or route._embed_body_fields
        or field.field_info.media_type != "application/json"
        or not isinstance(model, type)
        or not issubclass(model, BaseModel)
        or not field.field_info.is_required()
    ):
        raise ValueError("unsupported body shape")
    return model


def _merge(properties, new):
    if properties.keys() & new.keys() or any(k.lower() in _RESERVED for k in new):
        raise ValueError("parameter collision or reserved input")
    properties.update(new)


@dataclass(frozen=True)
class _Contract:
    route: RouteContext
    model: type[BaseModel] | None
    fields: tuple
    schema: dict


def _contract(row, route):
    model = _body_type(route)
    path_fields = list(route.dependant.path_params)
    if row.policy == "range":
        # The raw route resolves its ID in the artifact-pinning dependency.
        path_fields.extend(
            f for dep in route.dependant.dependencies for f in dep.path_params
        )
    query_fields = {f.alias: f for f in route.dependant.query_params}
    selected = row.query.split()
    if (
        len(selected) != len(set(selected))
        or not query_fields.keys() >= set(selected)
        or any(
            f.field_info.is_required() and k not in selected
            for k, f in query_fields.items()
        )
    ):
        raise ValueError("unsupported query selection")
    if row.kind is QUERY and model:
        raise ValueError("unexpected query body")
    if {f.alias for f in path_fields} != route.param_convertors.keys():
        raise ValueError("path field mismatch")
    fields = []
    properties, required, defs = {}, set(), {}
    for f in [*path_fields, *(query_fields[k] for k in selected)]:
        name = f.alias
        path = f in path_fields
        adapter = (
            (_PROJECT if name in {"project_key"} else _ID)
            if path
            else _OVERRIDES.get(name)
        )
        if row.policy == "ticket_cursor":
            adapter = _TICKET_FILTERS.get(name, adapter)
        if row.policy == "activity" and name in {"kind", "source"}:
            adapter = _SEARCH if name == "kind" else _ID
        derived = _field_schema(f)
        if path and derived.get("type") != "string":
            raise ValueError("unsupported path field")
        if (
            derived.get("type") not in {"string", "integer", "boolean", None}
            or "$defs" in derived
        ):
            raise ValueError("unsupported query field")
        spec = (
            derived if adapter is None else {"allOf": [derived, adapter.json_schema()]}
        )
        if name == "limit":
            derived.pop("default", None)
            spec["default"] = 20
        _merge(properties, {name: spec})
        if f.field_info.is_required():
            required.add(name)
        fields.append((name, f, adapter, path))
    if model:
        props, mandatory, defs = _split_schema(model.model_json_schema())
        _merge(properties, props)
        required |= mandatory
    if row.policy in _MODELS:
        props, required, defs = _split_schema(_MODELS[row.policy].model_json_schema())
        # The adapter's public schema is narrower than the wire object. Both are validated.
        properties = props
        if row.policy in {"publish", "replace"} and not model:
            raise ValueError("expected page JSON body")
        if row.policy == "send":
            model = import_module("nm_svc_relay.app").Send
    elif row.policy == "range":
        _merge(properties, {"offset": _OFFSET.json_schema()})
        required.add("offset")
    elif row.policy in {"pages", "addresses"}:
        _merge(properties, {"limit": _LIMIT.json_schema() | {"default": 20}})
        if row.policy == "pages":
            _merge(properties, {"offset": _OFFSET.json_schema()})
        else:
            _merge(properties, {"cursor": _SEARCH.json_schema()})
    elif row.policy in {"ticket_patch", "comment"}:
        properties["body"] |= {"maxLength": 4000}
        if row.policy == "comment":
            properties["body"]["minLength"] = 1
        else:
            ref = properties["links"]["anyOf"][0]["items"]["$ref"]
            defs[ref.removeprefix("#/$defs/")]["properties"]["url"] |= {
                "format": "uri",
                "maxLength": 2000,
            }
    return _Contract(route, model, tuple(fields), _schema(properties, required, defs))


def _route_match(routes, method, path):
    for candidate in routes:
        if method in candidate.methods and candidate.path_regex.fullmatch(path):
            return candidate
    return None


@dataclass(frozen=True)
class _Call:
    path: str
    body: str | None = None
    offset: int = 0
    limit: int = 20
    preflight: str = ""
    version: int | None = None


@dataclass(frozen=True)
class ValidatedWrite:
    name: str
    read_after: str
    digest: str
    preview: dict
    _call: _Call
    _owner: object


class Registry:
    def __init__(self, manifests, relay, rows=ALLOWLIST):
        self._manifests = dict(manifests)
        self._relay = relay
        self._routes = {}
        self._entries = {}
        used = set()
        for row in rows:
            if row.name in self._entries or not re.fullmatch(
                r"[a-z_]+(?:\.[a-z_]+)+", row.name
            ):
                raise ValueError("duplicate or invalid name")
            if (
                row.service not in PROFILES
                or row.service not in manifests
                or row.policy not in _POLICIES
            ):
                raise ValueError("unknown service or policy")
            methods = (
                {"GET", "HEAD"}
                if row.kind is QUERY
                else {"POST", "PUT", "PATCH", "DELETE"}
                if row.kind is WRITE
                else set()
            )
            if (
                row.method not in methods
                or row.permanent
                or (
                    row.method == "DELETE"
                    and not (row.reversible and row.read_after and row.restore)
                )
            ):
                raise ValueError("invalid route authority")
            prefix = f"/{row.service}/api"
            if manifests[row.service].route + "/api" != prefix:
                raise ValueError("manifest prefix mismatch")
            if row.service not in self._routes:
                self._routes[row.service] = _routes(row.service)
            contracts = {}
            primary = {
                "trash": "files",
                "publish": "artifact",
                "replace": "artifact",
            }.get(row.policy, "")
            for variant, path in ((primary, row.path), *row.variants):
                identity = (row.service, row.method, path)
                if (
                    identity in used
                    or variant in contracts
                    or (row.method == "DELETE" and (row.service, path) in PERMANENT)
                ):
                    raise ValueError("duplicate or permanent route")
                matches = [
                    r
                    for r in self._routes[row.service]
                    if r.path == prefix + path and row.method in r.methods
                ]
                if len(matches) != 1 or matches[0].path_format != matches[0].path:
                    raise ValueError("expected exactly one route without converters")
                used.add(identity)
                contracts[variant] = _contract(row, matches[0])
            expected = {
                "trash": {"files", "folders"},
                "publish": {"artifact", "folder"},
                "replace": {"artifact", "folder"},
            }.get(row.policy, {""})
            if contracts.keys() != expected:
                raise ValueError("unexpected variants")
            self._entries[row.name] = (row, contracts)
        for row, _ in self._entries.values():
            if row.kind is WRITE and not self.is_query(row.read_after):
                raise ValueError("expected allowlisted read-after")
            if row.method == "DELETE" and not self.is_write(row.restore):
                raise ValueError("expected allowlisted restore")

    def is_query(self, name):
        return (
            type(name) is str
            and name in self._entries
            and self._entries[name][0].kind is QUERY
        )

    def is_write(self, name):
        return (
            type(name) is str
            and name in self._entries
            and self._entries[name][0].kind is WRITE
        )

    def _lookup(self, name, kind=None):
        if type(name) is not str or name not in self._entries:
            raise RegistryError(
                "unknown_action" if kind is WRITE else "unknown_resource"
            )
        row, contracts = self._entries[name]
        if kind is not None and row.kind is not kind:
            raise RegistryError("wrong_tool", name)
        return row, contracts

    def describe(self, name):
        row, contracts = self._lookup(name)
        return {
            "name": name,
            "kind": row.kind.value,
            "description": row.description,
            "params_schema": json.loads(
                json.dumps(next(iter(contracts.values())).schema)
            ),
        }

    def _prepare(self, name, params, kind):
        row, contracts = self._lookup(name, kind)
        try:
            return row, self._normalize(row, contracts, params)
        except RegistryError:
            raise
        except ValidationError as exc:
            issues = [
                {
                    "path": ("params" + "".join(f".{part}" for part in item["loc"]))[
                        :96
                    ],
                    "message": item["msg"][:160],
                }
                for item in exc.errors(
                    include_url=False, include_context=False, include_input=False
                )[:8]
            ]
            raise RegistryError("invalid_params", name, issues) from None
        except ValueError, KeyError, TypeError, RecursionError:
            raise RegistryError("invalid_params", name) from None

    def _normalize(self, row, contracts, params):
        if type(params) is not dict:
            raise ValueError
        _check_json(params)
        if len(json.dumps(params, ensure_ascii=False).encode()) > MAX_BODY:
            raise ValueError
        contract = next(iter(contracts.values()))
        schema = contract.schema
        missing = sorted(set(schema["required"]) - params.keys())
        extra = params.keys() - schema["properties"].keys()
        if missing or extra:
            issues = [
                {"path": f"params.{key}", "message": "Field required."}
                for key in missing[:8]
            ]
            if extra and len(issues) < 8:
                issues.append(
                    {"path": "params", "message": "Remove fields not in the schema."}
                )
            raise RegistryError("invalid_params", row.name, issues)
        args = dict(params)
        policy = row.policy
        if model := _MODELS.get(policy):
            args = model.model_validate(args).model_dump(exclude_unset=True)
        if policy == "trash":
            contract = contracts[args.pop("kind")]
        elif policy in {"publish", "replace"}:
            source = args.pop("source")
            contract = contracts[source]
            args[f"{source}_id"] = args.pop("id")
            if policy == "replace":
                args["id"] = args.pop("page_id")
        elif policy in {"apply", "undo"}:
            args["board_id"] = args.pop("id")
        elif policy in {"ticket_patch", "comment"} and "body" in args:
            TypeAdapter(
                Text if policy == "comment" else Annotated[str, Field(max_length=4000)]
            ).validate_python(args["body"], strict=True)
        path_args, query = {}, {}
        for name, field, adapter, path in contract.fields:
            if name not in args:
                if name == "limit":
                    args[name] = 20
                else:
                    continue
            value = args.pop(name)
            value = field._type_adapter.validate_python(value, strict=True)
            if adapter is not None:
                value = adapter.validate_python(value, strict=True)
            if path:
                path_args[name] = quote(value, safe="")
            else:
                query[name] = value
        route = contract.route
        full_path = route.path.format(**path_args)
        if _route_match(self._routes[row.service], row.method, full_path) is not route:
            raise ValueError("shadowed route")
        path = full_path.removeprefix(f"/{row.service}/api")
        offset, limit, preflight, version = (
            query.get("offset", 0),
            query.get("limit", 20),
            "",
            None,
        )
        if policy in {"range", "pages"}:
            offset = _OFFSET.validate_python(args.pop("offset", 0), strict=True)
        if policy in {"pages", "addresses"}:
            limit = _LIMIT.validate_python(args.pop("limit", 20), strict=True)
        if policy == "addresses":
            query["limit"] = limit
            if "cursor" in args:
                cursor = _SEARCH.validate_python(args.pop("cursor"), strict=True)
                if not import_module("nm_svc_relay.app").canonical_address(cursor):
                    raise ValueError
                query["cursor"] = cursor
        if policy == "ticket_cursor" and "cursor" in query:
            model = import_module("nm_svc_tasks.model")
            try:
                model.read_ticket_cursor(query["cursor"])
            except model.TaskError:
                raise ValueError from None
        if policy == "activity" and (
            int(query.get("before", "0")) >= 2**63
            or not {v.strip() for v in query.get("kind", "").split(",") if v}
            <= import_module("nm_svc_activity.app").KNOWN_KINDS
        ):
            raise ValueError
        if policy == "search" and query.get("q"):
            query["everywhere"] = "1"
        if policy == "replace":
            preflight = path.rsplit("/", 1)[0]
            version = args.pop("version")
            self._check_preflight(row, "GET", preflight, "/pages/{id}")
        if policy in {"apply", "undo"}:
            preflight = f"/boards/{path_args['board_id']}/presence"
            self._check_preflight(row, "POST", preflight, "/boards/{board_id}/presence")
            if policy == "apply":
                args["summary"] = "Apply approved board operations"
        if policy == "send":
            # Validate the complete wire body before any relay enrollment/renewal request.
            args["id"] = "0" * 32
        body = None
        if contract.model:
            adapter = (
                route.body_field._type_adapter
                if route.body_field
                else TypeAdapter(contract.model)
            )
            value = adapter.validate_python(args, strict=True, extra="forbid")
            args = value.model_dump(mode="json", by_alias=True, exclude_unset=True)
            if policy == "ticket_patch":
                for link in args.get("links") or []:
                    url = link["url"]
                    parsed = urlsplit(url)
                    if (
                        len(url) > 2000
                        or parsed.scheme not in {"http", "https"}
                        or not parsed.hostname
                        or parsed.username is not None
                        or any(ch.isspace() for ch in url)
                    ):
                        raise ValueError
            body = json.dumps(args, ensure_ascii=False, allow_nan=False)
            body.encode()
        elif args:
            body = json.dumps(args, ensure_ascii=False, allow_nan=False)
            body.encode()
        if query:
            path += "?" + urlencode(query, doseq=True)
        return _Call(path, body, offset, limit, preflight, version)

    def _check_preflight(self, row, method, path, template):
        prefix = f"/{row.service}/api"
        route = _route_match(self._routes[row.service], method, prefix + path)
        if route is None or route.path != prefix + template:
            raise ValueError("preflight route mismatch")

    def query(self, name, params):
        row, call = self._prepare(name, params, QUERY)
        return self._execute(row, call)

    def prepare_write(self, name, params):
        row, call = self._prepare(name, params, WRITE)
        digest = hashlib.sha256(
            json.dumps([name, params], sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        fields = dict(params)
        target_field = next(
            (k for k in ("page_id", "to", "id", "key", "project_key") if k in fields),
            None,
        )
        target = fields.pop(target_field, name)
        kind = {"project_key": "project", "to": "relay address"}.get(
            target_field, name.split(".")[0]
        )
        if row.policy == "publish":
            kind = "page source"
        elif row.restore:
            kind = "folder" if params["kind"] == "folders" else "artifact"
        elif name == "artifact.restore":
            kind = "trash entry"
        undo = row.undo or (
            f"Run {row.restore} to restore the item." if row.restore else None
        )
        preview = {
            "action": f"{row.description.rstrip('.')} ({name})",
            "target": {"kind": kind, "id": target, "label": target},
            "body": fields.pop("body", None)
            if row.policy in {"comment", "send"}
            else None,
            "changes": [
                {
                    "field": k,
                    "before": None,
                    "after": v
                    if isinstance(v, str)
                    else json.dumps(v, ensure_ascii=False, sort_keys=True),
                }
                for k, v in fields.items()
            ]
            or None,
            "reversible": bool(undo),
            "undo": undo,
            "read_after": row.read_after,
        }
        return ValidatedWrite(name, row.read_after, digest, preview, call, self)

    def execute_write(self, validated, operation_id):
        if type(validated) is not ValidatedWrite or validated._owner is not self:
            raise RegistryError("invalid_params")
        row, _ = self._lookup(validated.name, WRITE)
        return self._execute(row, validated._call, operation_id)

    def _execute(self, row, call, operation_id=None):
        manifest = self._manifests[row.service]
        write = row.kind is WRITE
        policy = row.policy
        payload = json.loads(call.body) if call.body is not None else None
        if policy == "send":
            if type(operation_id) is not str or not re.fullmatch(
                r"[0-9a-f]{32}", operation_id
            ):
                raise RegistryError("invalid_params")
            payload["id"] = operation_id
        bearer = None
        try:
            if policy == "range":
                return _cap(_read_range(manifest, call.path, call.offset))
            if row.service == "relay":
                bearer = self._relay.token()
                if bearer is None:
                    return {"error": "not_enrolled"}
            if policy == "replace":
                status, current = request(
                    manifest, "GET", call.preflight, strict_result=True
                )
                if status != 200:
                    return _failure(row, status)
                # PUT does not support atomic compare-and-set.
                if (
                    not isinstance(current, dict)
                    or current.get("version") != call.version
                ):
                    return _failure(row, 409)
            if policy in {"apply", "undo"}:
                status, presence = request(
                    manifest,
                    "POST",
                    call.preflight,
                    {"status": row.description.rstrip(".")},
                    author=True,
                    strict_result=True,
                )
                presence_id = (
                    presence.get("presence_id") if isinstance(presence, dict) else None
                )
                if status != 201 or not isinstance(presence_id, str):
                    return {"error": "write_failed"}
                payload = (payload or {}) | {"presence_id": presence_id}
            status, value = request(
                manifest,
                row.method,
                call.path,
                payload,
                bearer,
                author=write,
                inbox=policy == "inbox",
                strict_result=True,
            )
        except UpstreamTooLarge:
            result = {"error": "result_too_large"}
            if write:
                result["read_after"] = row.read_after
            return result
        except OSError, HTTPException, ValueError:
            return _failure(row, 503)
        if not 200 <= status < 300:
            return _failure(row, status)
        if policy == "pages" and isinstance(value, list):
            end = call.offset + call.limit
            value = {
                "pages": value[call.offset : end],
                "next_offset": end if end < len(value) else None,
            }
        if isinstance(value, dict):
            if "offset" in row.query.split() and type(value.get("total")) is int:
                end = call.offset + call.limit
                value = value | {
                    "next_offset": end
                    if end <= 2**31 - 1 and end < value["total"]
                    else None
                }
            if policy == "activity" and "next" in value:
                value = value | {"next_before": value["next"]}
            if policy == "projects" and isinstance(value.get("items"), list):
                value = value | {
                    "items": [
                        {k: v for k, v in item.items() if k != "id"}
                        if isinstance(item, dict)
                        else item
                        for item in value["items"]
                    ]
                }
        if not isinstance(value, (dict, list)):
            return _failure(row, 503)
        return _cap(_project(value, fields=PROFILES[row.service]), row.read_after)


def _cap(value, read_after=""):
    try:
        wire = {"ok": True, "receipt": value} if read_after else value
        if len(json.dumps(wire, allow_nan=False)) <= MAX_RESULT_TEXT:
            return value
    except ValueError:
        return (
            {"error": "read_failed"}
            if not read_after
            else {"error": "outcome_unknown", "read_after": read_after}
        )
    result = {"error": "result_too_large"}
    if read_after:
        result["read_after"] = read_after
    return result


def _failure(row, status):
    if status == 404:
        return {"error": "not_found"}
    if row.kind is WRITE:
        if status in {409, 412} or status >= 500:
            return {
                "error": "conflict" if status < 500 else "outcome_unknown",
                "read_after": row.read_after,
            }
        return {"error": "write_failed"}
    return {"error": "upstream_unavailable" if status >= 500 else "read_failed"}


def _project(value, depth=0, *, fields):
    if depth > 6:
        return None
    if isinstance(value, dict):
        return {
            k: _project(v, depth + 1, fields=fields)
            for k, v in value.items()
            if k in fields
        }
    if isinstance(value, list):
        return [_project(v, depth + 1, fields=fields) for v in value[:30]]
    return value[:4000] if isinstance(value, str) else value


def _read_range(manifest, path, offset):
    connection = HTTPConnection(LOOPBACK, manifest.port, timeout=2)
    try:
        connection.request(
            "GET",
            manifest.route + "/api" + path,
            headers={"Range": f"bytes={offset}-{offset + 4095}"},
        )
        with connection.getresponse() as response:
            if response.status == 404:
                return {"error": "not_found"}
            if response.status == 416:
                return {"error": "offset_out_of_range"}
            if response.status == 206:
                mime = (response.getheader("Content-Type") or "").split(";")[0]
                if not (
                    mime.startswith("text/")
                    or mime in {"application/json", "application/xml"}
                ):
                    return {"error": "not_text"}
                match = re.fullmatch(
                    r"bytes (\d+)-(\d+)/(\d+)",
                    response.getheader("Content-Range") or "",
                )
                if (
                    not match
                    or int(match[1]) != offset
                    or not offset <= int(match[2]) < min(int(match[3]), offset + 4096)
                ):
                    return {"error": "read_failed"}
                data = response.read(4097)
                if len(data) != int(match[2]) - offset + 1:
                    return {"error": "read_failed"}
                end = offset + len(data)
                return {
                    "text": data.decode("utf-8", "replace"),
                    "offset": offset,
                    "next_offset": end if end < int(match[3]) else None,
                }
            return {
                "error": "upstream_unavailable"
                if response.status >= 500
                else "read_failed"
            }
    except OSError, HTTPException, ValueError:
        return {"error": "upstream_unavailable"}
    finally:
        connection.close()
