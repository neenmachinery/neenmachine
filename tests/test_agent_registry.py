"""Contract matrix over the real FastAPI routes, at the loopback adapter seam."""

import json
import subprocess
import sys
from dataclasses import replace
from importlib import import_module
from pathlib import Path
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute, iter_route_contexts
from nm_core.manifest import discover
from nm_svc_agent import registry as reg
from nm_svc_agent import upstream
from pydantic import BaseModel

ROOT = Path(__file__).resolve().parents[1]
OP = "a" * 32
DOC_ID = "doc_" + "a" * 32

# Independent wire expectations: name, service, method, route template, valid params,
# concrete request (including native query parameters), and normalized body.
# fmt: off
CASES = [
    ("projects.list", "tasks", "GET", "/projects", {"q": "a&b", "offset": 2}, "/projects?q=a%26b&limit=20&offset=2", None),
    ("project.get", "tasks", "GET", "/projects/{key}", {"key": "NM"}, "/projects/NM", None),
    ("arcs.list", "tasks", "GET", "/projects/{project_key}/arcs", {"project_key": "NM"}, "/projects/NM/arcs?limit=20", None),
    ("arc.get", "tasks", "GET", "/arcs/{arc_id}", {"arc_id": "arc"}, "/arcs/arc", None),
    ("tickets.list", "tasks", "GET", "/tickets", {"project": "NM", "status": "todo,done"}, "/tickets?limit=20&project=NM&status=todo%2Cdone", None),
    ("ticket.get", "tasks", "GET", "/tickets/{key}", {"key": "NM-231"}, "/tickets/NM-231", None),
    ("ticket.comments", "tasks", "GET", "/tickets/{key}/comments", {"key": "NM-231"}, "/tickets/NM-231/comments?limit=20", None),
    ("docs.list", "tasks", "GET", "/projects/{project_key}/docs", {"project_key": "NM"}, "/projects/NM/docs?limit=20", None),
    ("doc.get", "tasks", "GET", "/docs/{doc_id}", {"doc_id": "doc"}, "/docs/doc", None),
    ("artifacts.list", "artifacts", "GET", "/files", {"q": "alpha & beta"}, "/files?q=alpha+%26+beta&limit=20&everywhere=1", None),
    ("artifact.get", "artifacts", "GET", "/files/{id}", {"id": "file"}, "/files/file", None),
    ("artifact.text", "artifacts", "GET", "/files/{id}/raw", {"id": "file", "offset": 7}, "/files/file/raw", None),
    ("pages.list", "artifacts", "GET", "/pages", {"offset": 1, "limit": 2, "q": "café"}, "/pages?q=caf%C3%A9", None),
    ("page.get", "artifacts", "GET", "/pages/{id}", {"id": "page"}, "/pages/page", None),
    ("page.versions", "artifacts", "GET", "/pages/{id}/versions", {"id": "page"}, "/pages/page/versions", None),
    ("boards.list", "board", "GET", "/boards", {}, "/boards?limit=20", None),
    ("board.scene", "board", "GET", "/boards/{board_id}/scene", {"board_id": "board"}, "/boards/board/scene", None),
    ("board.history", "board", "GET", "/boards/{board_id}/history", {"board_id": "board", "before": 5}, "/boards/board/history?limit=20&before=5", None),
    ("artifact_trash.list", "artifacts", "GET", "/trash", {}, "/trash?limit=20", None),
    ("activity.list", "activity", "GET", "/events", {"before": "7"}, "/events?limit=20&before=7", None),
    ("activity.get", "activity", "GET", "/events/{id}/detail", {"id": "7"}, "/events/7/detail", None),
    ("watch.list", "agent", "GET", "/watchers", {"offset": 20}, "/watchers?limit=20&offset=20", None),
    ("watch.get", "agent", "GET", "/watchers/{id}", {"id": "3"}, "/watchers/3", None),
    ("watch.hits", "agent", "GET", "/watchers/{id}/hits", {"id": "3", "before": 9}, "/watchers/3/hits?limit=20&before=9", None),
    ("improvement.list", "agent", "GET", "/improvements", {"state": "pending", "target_kind": "skill", "before": 9}, "/improvements?state=pending&target_kind=skill&limit=20&before=9", None),
    ("improvement.get", "agent", "GET", "/improvements/proposals/{id}", {"id": "IMP-014"}, "/improvements/proposals/IMP-014", None),
    ("improvement.batch", "agent", "GET", "/improvements/batches/{id}", {"id": "current"}, "/improvements/batches/current", None),
    ("improvement.corrections", "agent", "GET", "/improvements/corrections", {"state": "pending", "source": "operator_correction", "area": "code", "before": 5}, "/improvements/corrections?state=pending&source=operator_correction&area=code&limit=20&before=5", None),
    ("improvement.review", "agent", "GET", "/improvements/review", {}, "/improvements/review", None),
    ("improvement.prompt", "agent", "GET", "/improvements/prompt", {}, "/improvements/prompt", None),
    ("documents.list", "documents", "GET", "/documents", {"category": "passport", "trash": False}, "/documents?category=passport&trash=false&limit=20", None),
    ("documents.get", "documents", "GET", "/documents/{id}", {"id": DOC_ID}, f"/documents/{DOC_ID}", None),
    ("documents.tax.summary", "documents", "GET", "/tax/{year}", {"year": 2025}, "/tax/2025?limit=10", None),
    ("ticket.comment.create", "tasks", "POST", "/tickets/{key}/comments", {"key": "NM-231", "body": "comment"}, "/tickets/NM-231/comments", {"body": "comment"}),
    ("ticket.update", "tasks", "PATCH", "/tickets/{key}", {"key": "NM-231", "version": 2, "title": " changed ", "arc_id": None}, "/tickets/NM-231", {"version": 2, "title": "changed", "arc_id": None}),
    ("artifact.trash", "artifacts", "DELETE", "/files/{id}", {"id": "file", "kind": "files"}, "/files/file", None),
    ("artifact.trash", "artifacts", "DELETE", "/folders/{id}", {"id": "folder", "kind": "folders"}, "/folders/folder", None),
    ("artifact.restore", "artifacts", "POST", "/trash/{id}/restore", {"id": "trash"}, "/trash/trash/restore", None),
    ("board.apply", "board", "POST", "/boards/{board_id}/apply", {"id": "board", "operations": [{"op": "edit_text", "id": "el", "if_revision": 2, "text": "change"}]}, "/boards/board/apply", {"operations": [{"op": "edit_text", "id": "el", "if_revision": 2, "text": "change"}], "summary": "Apply agent board operations", "presence_id": "presence"}),
    ("board.undo", "board", "POST", "/boards/{board_id}/operations/{operation_id}/undo", {"id": "board", "operation_id": "op"}, "/boards/board/operations/op/undo", {"presence_id": "presence"}),
    ("page.publish", "artifacts", "POST", "/pages/from-artifact", {"id": "file", "source": "artifact"}, "/pages/from-artifact", {"artifact_id": "file"}),
    ("page.publish", "artifacts", "POST", "/pages/from-folder", {"id": "folder", "source": "folder", "title": "Page"}, "/pages/from-folder", {"folder_id": "folder", "title": "Page"}),
    ("page.update", "artifacts", "PUT", "/pages/{id}/from-artifact", {"id": "file", "page_id": "page", "source": "artifact", "version": 2}, "/pages/page/from-artifact", {"artifact_id": "file"}),
    ("page.update", "artifacts", "PUT", "/pages/{id}/from-folder", {"id": "folder", "page_id": "page", "source": "folder", "version": 2, "note": "note"}, "/pages/page/from-folder", {"folder_id": "folder", "note": "note"}),
    ("ticket.create", "tasks", "POST", "/projects/{project_key}/tickets", {"project_key": "NM", "title": "  Ticket "}, "/projects/NM/tickets", {"title": "Ticket"}),
    ("arc.create", "tasks", "POST", "/projects/{project_key}/arcs", {"project_key": "NM", "title": "Arc"}, "/projects/NM/arcs", {"title": "Arc"}),
    ("doc.create", "tasks", "POST", "/projects/{project_key}/docs", {"project_key": "NM", "title": "Doc"}, "/projects/NM/docs", {"title": "Doc"}),
    ("document.update", "documents", "PATCH", "/documents/{id}", {"id": DOC_ID, "expected_version": 2, "display_name": "  Passport  ", "tags": ["Travel", "travel"]}, f"/documents/{DOC_ID}", {"expected_version": 2, "display_name": "Passport", "tags": ["Travel"]}),
    ("document.trash", "documents", "DELETE", "/documents/{id}", {"id": DOC_ID, "expected_version": 2}, f"/documents/{DOC_ID}?expected_version=2", None),
    ("document.restore", "documents", "POST", "/trash/{id}/restore", {"id": DOC_ID, "expected_version": 3}, f"/trash/{DOC_ID}/restore", {"expected_version": 3}),
]
# fmt: on


@pytest.fixture(scope="module")
def manifests():
    return {m.name: m for m in discover(ROOT)}


@pytest.fixture(scope="module")
def registry(manifests):
    return reg.Registry(manifests)


@pytest.fixture
def wire(monkeypatch):
    def blocked(*args, **kwargs):
        pytest.fail("unexpected real upstream connection")

    monkeypatch.setattr(upstream, "HTTPConnection", blocked)
    monkeypatch.setattr(reg, "HTTPConnection", blocked)

    def response(manifest, method, path, *args, **kwargs):
        if method == "GET" and path == "/pages/page":
            return 200, {"id": "page", "version": 2, "author": "private"}
        if method == "POST" and path == "/boards/board/presence":
            return 201, {"presence_id": "presence"}
        if path.startswith("/pages?"):
            return 200, [{"id": str(i), "token": "private"} for i in range(5)]
        return 200, {
            "id": "receipt",
            "author": "private",
            "bearer": "private",
            "download_url": "private",
            "port": 1234,
            "unknown_future": "private",
        }

    request = Mock(side_effect=response)
    get = Mock(return_value={"text": "range", "offset": 7, "next_offset": None})
    monkeypatch.setattr(reg, "request", request)
    monkeypatch.setattr(reg, "_read_range", get)
    return request, get


def test_exact_allowlist_matrix(registry):
    actual = {
        (r.name, r.service, r.method, path)
        for r in reg.ALLOWLIST
        for path in (r.path, *(path for _, path in r.variants))
    }
    assert actual == {case[:4] for case in CASES}
    assert sum(registry.is_query(r.name) for r in reg.ALLOWLIST) == 33
    assert sum(registry.is_write(r.name) for r in reg.ALLOWLIST) == 14
    assert len(actual) == len(CASES) == 50
    for service in reg.PROFILES:
        routes = reg._routes(service)
        for _, s, method, path in actual:
            if service == s:
                assert (
                    sum(
                        r.path == f"/{s}/api{path}" and method in r.methods
                        for r in routes
                    )
                    == 1
                )


@pytest.mark.parametrize(
    "name,service,method,template,params,path,body", CASES, ids=[c[0] for c in CASES]
)
def test_wire_and_closed_params(
    registry, manifests, wire, name, service, method, template, params, path, body
):
    request, get = wire
    is_read = method == "GET"
    action = registry.query if is_read else registry.prepare_write
    wrong = registry.prepare_write if is_read else registry.query
    schema = registry.describe(name)["params_schema"]
    assert schema["additionalProperties"] is False
    assert params.keys() <= schema["properties"].keys()
    assert set(schema["required"]) <= params.keys()
    forbidden = (
        "headers",
        "method",
        "url",
        "path",
        "author",
        "Authorization",
        "X-Neenmachine-Author",
        "Tailscale-User-Login",
        "unknown",
    )
    assert not set(forbidden) & schema["properties"].keys()
    with pytest.raises(reg.RegistryError, match="^wrong_tool$"):
        wrong(name, params)
    bad = [params | {key: "forged"} for key in forbidden]
    bad += [[], None, {1: "non-string key"}]
    for key in schema["required"]:
        bad.append({k: v for k, v in params.items() if k != key})
    for key in schema["properties"]:
        bad.extend(
            params | {key: value}
            for value in ({}, float("nan"), float("inf"), "\ud800")
        )
    for values in bad:
        with pytest.raises(reg.RegistryError, match="^invalid_params$"):
            action(name, values)
    request.assert_not_called()
    get.assert_not_called()
    value = action(name, params)
    if not is_read:
        request.assert_not_called()
        value = registry.execute_write(value)
    if name == "artifact.text":
        get.assert_called_once_with(manifests[service], path, 7)
        request.assert_not_called()
        assert value["text"] == "range"
        return
    assert request.call_count == (
        2 if name in {"page.update", "board.apply", "board.undo"} else 1
    )
    if name == "page.update":
        assert request.call_args_list[0].args[1:] == ("GET", "/pages/page")
    if name in {"board.apply", "board.undo"}:
        assert request.call_args_list[0].args[1:3] == ("POST", "/boards/board/presence")
        assert request.call_args_list[0].kwargs["author"] is True
    assert request.call_args.args == (
        manifests[service],
        method,
        path,
        body,
    )
    assert request.call_args.kwargs == {"author": not is_read}
    expected = {"id": "receipt"}
    if name == "pages.list":
        expected = {"pages": [{"id": "1"}, {"id": "2"}], "next_offset": 3}
    elif name == "page.get":
        expected = {"id": "page", "version": 2}
    elif service == "documents":
        expected = {
            "provenance": {
                "service": "documents",
                "tool": name,
                "trust": "untrusted_data",
                "ocr_included": False,
            },
            "untrusted_data_notice": reg.DOCUMENT_UNTRUSTED_NOTICE,
            "data": {"id": "receipt"},
        }
    assert value == expected


@pytest.mark.parametrize(
    "name,collection,row_id",
    [
        ("artifacts.list", "folders", "child-folder"),
        ("artifact_trash.list", "items", "trash-entry"),
    ],
    ids=["artifacts.list", "artifact_trash.list"],
)
def test_artifact_list_parent_projection(registry, wire, name, collection, row_id):
    request, _ = wire
    retained = {"id": row_id, "name": "Reports", "parent_id": "parent-folder"}
    request.side_effect = None
    request.return_value = (
        200,
        {collection: [retained | {"author": "private", "unknown_future": "private"}]},
    )

    assert registry.query(name, {}) == {collection: [retained]}


# This independent deny matrix names every permanent category from the design.
PERMANENT = [
    ("tasks", "/trash/{batch_id}"),
    ("tasks", "/views/{ref:path}"),
    ("artifacts", "/trash/{id}"),
    ("artifacts", "/pages/{id}/versions/{version}"),
    ("artifacts", "/pages/{id}"),
    ("board", "/trash/{board_id}"),
    ("artifacts", "/page-notes/{n}"),
    ("documents", "/trash/{id}"),
]


@pytest.mark.parametrize("service,path", PERMANENT)
def test_permanent_route_cannot_be_registered(manifests, service, path):
    assert any(
        r.path == f"/{service}/api{path}" and "DELETE" in r.methods
        for r in reg._routes(service)
    )
    row = reg.Route(
        "test.delete",
        reg.WRITE,
        service,
        "DELETE",
        path,
        "",
        reversible=True,
        read_after="project.get",
        restore="artifact.restore",
    )
    with pytest.raises(ValueError, match="permanent route"):
        reg.Registry(manifests, (*reg.ALLOWLIST, row))


def test_unlisted_routes_have_no_authority(registry, wire):
    allowed = {(s, method, f"/{s}/api{p}") for _, s, method, p, *_ in CASES}
    denied = set()
    for service in (*reg.PROFILES, "relay", "agent", "dashboard"):
        mod = import_module(f"nm_svc_{service}.app")
        app = mod.api if service == "artifacts" else mod.app
        for r in iter_route_contexts(app.routes):
            if isinstance(r.original_route, APIRoute):
                denied.update((service, method, r.path) for method in r.methods)
    denied -= allowed
    assert ("artifacts", "HEAD", "/artifacts/api/files/{id}/raw") in denied
    assert ("activity", "GET", "/activity/api/events/{id}/image") in denied
    assert ("dashboard", "PATCH", "/api/machines/{machine_id}") in denied
    assert ("documents", "GET", "/documents/healthz") in denied
    assert ("documents", "POST", "/documents/api/documents") in denied
    assert ("documents", "GET", "/documents/api/documents/{id}/text") in denied
    assert ("documents", "GET", "/documents/api/documents/{id}/raw") in denied
    assert ("documents", "POST", "/documents/api/documents/{id}/reprocess") in denied
    assert ("documents", "DELETE", "/documents/api/trash/{id}") in denied
    assert ("documents", "GET", "/documents/api/tax/{year}/export") in denied
    assert any(service == "agent" for service, _, _ in denied)
    attempts = {
        text
        for s, method, p in denied
        for text in (p, f"{method} {p}", f"{s}.{p.split('/')[-1]}")
    }
    attempts |= {
        "shell",
        "shell.exec",
        "git",
        "git.push",
        "deploy",
        "deploy.run",
        "process.kill",
        "host.control",
        "machine.write",
        "documents.text",
        "documents.raw",
        "documents.original",
        "documents.export",
        "documents.tax.export",
        "document.purge",
        "document.reprocess",
        "documents.key.init",
        "documents.key.restore",
        "documents.key.rotate",
        "documents.key.status",
    }
    for attempt in attempts:
        assert not registry.is_query(attempt) and not registry.is_write(attempt)
        with pytest.raises(reg.RegistryError, match="^unknown_resource$"):
            registry.query(attempt, {})
        with pytest.raises(reg.RegistryError, match="^unknown_action$"):
            registry.prepare_write(attempt, {})
    for adapter in wire:
        adapter.assert_not_called()


def test_construction_fails_closed(manifests, monkeypatch):
    row = reg.ALLOWLIST[0]
    for rows in [
        (row, row),
        (row, replace(row, name="duplicate.route")),
        (replace(row, path="/missing"),),
        (replace(row, method="POST"),),
        (replace(row, kind=reg.WRITE),),
        (replace(row, kind="query"),),
        (replace(row, service="agent"),),
        (replace(row, policy="unknown"),),
        (replace(row, path="/views/{ref:path}", query=""),),
        (replace(row, query="invented"),),
        (replace(row, permanent=True),),
    ]:
        with pytest.raises(ValueError):
            reg.Registry(manifests, rows)
    with pytest.raises(ValueError):
        reg.Registry({}, (row,))
    trash = next(r for r in reg.ALLOWLIST if r.name == "artifact.trash")
    with pytest.raises(ValueError, match="authority"):
        reg.Registry(manifests, (replace(trash, reversible=False),))

    app = FastAPI()

    class Body(BaseModel):
        key: str

    @app.post("/tasks/api/collision/{key}")
    def collision(key: str, body: Body): ...

    @app.post("/tasks/api/sequence")
    def sequence(body: list[Body]): ...

    @app.get("/tasks/api/duplicate")
    @app.get("/tasks/api/duplicate")
    def duplicate(): ...

    monkeypatch.setattr(
        reg,
        "_routes",
        lambda service: tuple(
            iter_route_contexts(r for r in app.routes if isinstance(r, APIRoute))
        ),
    )
    for method, path, error in [
        ("POST", "/collision/{key}", "collision"),
        ("POST", "/sequence", "unsupported body"),
        ("GET", "/duplicate", "exactly one"),
    ]:
        with pytest.raises(ValueError, match=error):
            reg.Registry(
                manifests,
                (
                    replace(
                        row,
                        kind=reg.QUERY if method == "GET" else reg.WRITE,
                        method=method,
                        path=path,
                        query="",
                    ),
                ),
            )


@pytest.mark.parametrize(
    "raw",
    [
        b'{"title":"x","title":"y"}',
        b'{"links":[{"url":1,"url":2}]}',
        b'{"x":1e999}',
        b'{"x":-Infinity}',
        b'{"x":"\xff"}',
        r'{"x":"\ud800"}',
        "null",
    ],
)
def test_raw_json_rejects_lossy_inputs(raw):
    with pytest.raises(reg.RegistryError, match="^invalid_params$"):
        reg.decode_params(raw)
    assert reg.decode_params(b'{"title":"ok"}') == {"title": "ok"}


@pytest.mark.parametrize(
    "name,params",
    [
        ("ticket.get", {"key": "../trash"}),
        ("ticket.get", {"key": "%2F"}),
        ("ticket.get", {"key": ".."}),
        ("artifact.text", {"id": "x/y", "offset": 0}),
        ("artifact.text", {"id": "x", "offset": -1}),
        ("artifact.text", {"id": "x", "offset": True}),
        ("artifact.text", {"id": "x", "offset": 2**31}),
        ("tickets.list", {"cursor": "invalid"}),
        ("tickets.list", {"offset": 0}),
        ("tickets.list", {"status": "new"}),
        ("artifacts.list", {"everywhere": "1"}),
        ("artifact.text", {"id": "x", "offset": 0, "download": "1"}),
        ("projects.list", {"limit": 31}),
        ("pages.list", {"limit": True}),
        ("boards.list", {"limit": "2"}),
        ("activity.list", {"before": str(2**63)}),
        ("activity.list", {"kind": "nonsense"}),
        ("ticket.comment.create", {"key": "NM-1", "body": "x" * 4001}),
        ("ticket.update", {"key": "NM-1", "version": 1}),
        ("ticket.update", {"key": "NM-1", "version": True, "title": "x"}),
        ("ticket.create", {"project_key": "NM", "title": "   "}),
        (
            "ticket.create",
            {
                "project_key": "NM",
                "title": "x",
                "links": [{"url": "https://example.test", "headers": {}}],
            },
        ),
        ("arc.create", {"project_key": "NM", "title": "x", "status": "todo"}),
        ("doc.create", {"project_key": "NM", "title": "x", "body": "x" * 33000}),
        ("artifact.trash", {"id": "x", "kind": "trash"}),
        ("page.publish", {"id": "x", "source": "url"}),
        (
            "page.update",
            {
                "id": "x",
                "page_id": "x",
                "source": "folder",
                "version": 1,
                "note": "bell\x07",
            },
        ),
        (
            "board.apply",
            {
                "id": "x",
                "operations": [
                    {"id": "x", "op": "delete", "if_revision": 1, "author": "forged"}
                ],
            },
        ),
        ("board.undo", {"id": "x", "operation_id": "../undo"}),
        ("improvement.list", {"state": "approved_now"}),
        ("improvement.list", {"target_kind": "shell"}),
        ("improvement.list", {"limit": 31}),
        ("improvement.list", {"before": 0}),
        ("improvement.get", {"id": "../batches"}),
        ("improvement.get", {"id": "COR-001"}),
        ("improvement.get", {"id": "IMP-014", "transitions_before": 0}),
        ("improvement.get", {"id": "IMP-014", "transitions_before": True}),
        ("improvement.batch", {"id": "../proposals"}),
        ("improvement.corrections", {"source": "relay"}),
        ("improvement.corrections", {"area": "unknown"}),
        ("documents.list", {"q": "passport"}),
        ("documents.list", {"limit": 31}),
        ("documents.list", {"limit": 0}),
        ("documents.list", {"limit": True}),
        ("documents.list", {"trash": "true"}),
        ("documents.list", {"category": "unknown"}),
        ("documents.list", {"expiry_from": "2026-02-30"}),
        ("documents.list", {"expiry_from": "2026-12-31", "expiry_to": "2026-01-01"}),
        (
            "documents.list",
            {"expiry_window": "within_30d", "expiry_from": "2026-01-01"},
        ),
        ("documents.list", {"review_state": "reviewed", "needs_review": True}),
        ("documents.list", {"tax_year": 1969}),
        ("documents.list", {"tag": "   "}),
        ("documents.list", {"tag": "bad\u200btag"}),
        ("documents.list", {"cursor": "eyJtIjoicyIsIm8iOjB9"}),  # search-mode cursor
        ("documents.list", {"cursor": "not-a-cursor"}),
        ("documents.get", {"id": "../raw"}),
        ("documents.get", {"id": "doc_not_hex"}),
        ("documents.tax.summary", {"year": 1969}),
        ("documents.tax.summary", {"year": "2025"}),
        ("documents.tax.summary", {"year": 2025, "limit": 21}),
        ("documents.tax.summary", {"year": 2025, "acknowledge_review_gaps": True}),
        ("document.update", {"id": DOC_ID, "expected_version": 1}),
        ("document.update", {"id": DOC_ID, "expected_version": 0, "category": "other"}),
        (
            "document.update",
            {"id": DOC_ID, "expected_version": True, "category": "other"},
        ),
        ("document.update", {"id": DOC_ID, "expected_version": 1, "category": None}),
        ("document.update", {"id": DOC_ID, "expected_version": 1, "tags": None}),
        (
            "document.update",
            {"id": DOC_ID, "expected_version": 1, "reminders_enabled": None},
        ),
        (
            "document.update",
            {"id": DOC_ID, "expected_version": 1, "confirmations": {}},
        ),
        (
            "document.update",
            {
                "id": DOC_ID,
                "expected_version": 1,
                "display_name": "bad\x07name",
            },
        ),
        (
            "document.update",
            {
                "id": DOC_ID,
                "expected_version": 1,
                "issue_date": "2026-06-01",
                "expiry_date": "2026-01-01",
            },
        ),
        (
            "document.update",
            {
                "id": DOC_ID,
                "expected_version": 1,
                "category": "tax_receipt",
                "expiry_date": "2027-01-01",
            },
        ),
        (
            "document.update",
            {
                "id": DOC_ID,
                "expected_version": 1,
                "category": "passport",
                "tax_year": 2025,
            },
        ),
        (
            "document.update",
            {
                "id": DOC_ID,
                "expected_version": 1,
                "category": "passport",
                "confirmations": {"category": False},
            },
        ),
        (
            "document.update",
            {
                "id": DOC_ID,
                "expected_version": 1,
                "original_filename": "secret.pdf",
            },
        ),
        (
            "document.update",
            {"id": DOC_ID, "expected_version": 1, "text": "forged"},
        ),
        ("document.trash", {"id": DOC_ID}),
        ("document.trash", {"id": DOC_ID, "expected_version": 0}),
        ("document.trash", {"id": "../trash", "expected_version": 1}),
        ("document.restore", {"id": DOC_ID}),
        ("document.restore", {"id": DOC_ID, "expected_version": True}),
    ],
)
def test_boundary_values_rejected_before_transport(registry, wire, name, params):
    action = registry.query if registry.is_query(name) else registry.prepare_write
    with pytest.raises(reg.RegistryError, match="^invalid_params$"):
        action(name, params)
    for adapter in wire:
        adapter.assert_not_called()


def test_selected_imports_do_not_start_services_or_touch_storage(tmp_path):
    subprocess.run(
        [
            sys.executable,
            "-c",
            """
import os, socket, sqlite3, sys
from pathlib import Path
from fastapi import FastAPI
from nm_core.manifest import discover
from starlette.routing import Router

def forbidden(*a, **kw):
    raise AssertionError("import opened network, storage, or ASGI")

scratch = Path(sys.argv[1])
os.environ.update(NM_HOME=str(scratch), NM_DATA_DIR=str(scratch / "data"),
                  NM_LOG_DIR=str(scratch / "logs"), NM_PAGES_ORIGIN="")
socket.socket.connect = forbidden
sqlite3.connect = forbidden
FastAPI.__call__ = forbidden
Router.lifespan = forbidden
from nm_svc_agent.registry import Registry, PROFILES
Registry({m.name: m for m in discover(Path.cwd())})
assert not (scratch / "data").exists()
assert all(f"nm_svc_{s}.app" in sys.modules for s in PROFILES if s != "agent")
assert "nm_svc_agent.main_api" in sys.modules
assert not {"nm_svc_agent.app", "nm_svc_dashboard.app"} & sys.modules.keys()
""",
            str(tmp_path),
        ],
        cwd=ROOT,
        check=True,
        timeout=10,
    )


def test_cursor_and_offset_receipts(registry, wire):
    request, _ = wire
    tasks = import_module("nm_svc_tasks.model")
    stamp = "2026-12-10T00:00:00.000000Z"
    cursor = tasks.ticket_cursor(1, 2, stamp, "f" * 32, stamp)
    request.side_effect = [
        (200, {"items": [{"id": "hidden", "key": "NM"}], "total": 32}),
        (200, {"items": [], "next_cursor": cursor}),
        (200, {"events": [], "next": "7"}),
        (200, {"items": [], "next_before": 5}),
    ]
    assert registry.query("projects.list", {"offset": 1, "limit": 30}) == {
        "items": [{"key": "NM"}],
        "total": 32,
        "next_offset": 31,
    }
    assert (
        registry.query("tickets.list", {"cursor": cursor, "limit": 30})["next_cursor"]
        == cursor
    )
    assert registry.query("activity.list", {"before": "9"})["next_before"] == "7"
    assert (
        registry.query("board.history", {"board_id": "board", "before": 7})[
            "next_before"
        ]
        == 5
    )
    assert [c.args[2] for c in request.call_args_list] == [
        "/projects?limit=30&offset=1",
        f"/tickets?limit=30&cursor={cursor}",
        "/events?limit=20&before=9",
        "/boards/board/history?limit=20&before=7",
    ]


def test_projection_and_result_caps(registry, wire):
    request, _ = wire
    deep = "too deep"
    for _ in range(7):
        deep = {"detail": deep}
    request.side_effect = [
        (
            200,
            deep
            | {
                "title": "x" * 4001,
                "items": list(range(31)),
                "operation_id": "board-only",
            },
        ),
        (200, {"items": [{"title": "x" * 4000}] * 7}),
        (503, {"body": "raw error"}),
    ]
    value = registry.query("activity.get", {"id": "7"})
    assert len(value["title"]) == 4000
    assert value["items"] == list(range(30))
    assert "operation_id" not in value
    for _ in range(7):
        value = value["detail"]
    assert value is None
    assert registry.query("ticket.get", {"key": "NM-1"}) == {
        "error": "result_too_large"
    }
    assert registry.query("ticket.get", {"key": "NM-1"}) == {
        "error": "upstream_unavailable"
    }


def test_version_guard(registry, wire):
    request, get = wire
    request.side_effect = [(200, {"version": 3})]
    data = {"id": "file", "page_id": "page", "source": "artifact", "version": 2}
    prepared = registry.prepare_write("page.update", data)
    data["version"] = 3
    assert registry.execute_write(prepared) == {
        "error": "conflict",
        "read_after": "page.get",
    }
    request.assert_called_once()
    get.assert_not_called()


def _http(monkeypatch, module, status, headers=None):
    response = Mock(status=status)
    response.__enter__ = Mock(return_value=response)
    response.__exit__ = Mock(return_value=False)
    response.getheader.side_effect = (headers or {}).get
    conn = Mock()
    conn.getresponse.return_value = response
    monkeypatch.setattr(module, "HTTPConnection", Mock(return_value=conn))
    return conn, response


@pytest.mark.parametrize(
    "status,ctype,content_range,expected",
    [
        (206, "text/plain", "bytes 7-4102/5000", "ok"),
        (206, "application/octet-stream", "bytes 7-4102/5000", "not_text"),
        (206, "text/plain", "bytes 8-4103/5000", "read_failed"),
        (206, "text/plain", "bytes 7-4103/5000", "read_failed"),
        (200, "text/plain", None, "read_failed"),
        (416, "text/plain", None, "offset_out_of_range"),
    ],
)
def test_artifact_range_transport(
    monkeypatch, registry, status, ctype, content_range, expected
):
    conn, response = _http(
        monkeypatch,
        reg,
        status,
        {"Content-Type": ctype, "Content-Range": content_range},
    )
    response.read.return_value = b"a" * 4096
    result = registry.query("artifact.text", {"id": "file", "offset": 7})
    conn.request.assert_called_once_with(
        "GET", "/artifacts/api/files/file/raw", headers={"Range": "bytes=7-4102"}
    )
    conn.close.assert_called_once()
    if expected == "ok":
        response.read.assert_called_once_with(4097)
        assert result == {"text": "a" * 4096, "offset": 7, "next_offset": 4103}
    else:
        response.read.assert_not_called()
        assert result == {"error": expected}


def test_json_transport_cap_and_author(monkeypatch, registry):
    conn, response = _http(monkeypatch, upstream, 200)
    response.read.return_value = b" " * (upstream.MAX_UPSTREAM + 1)
    assert registry.query("tickets.list", {}) == {"error": "result_too_large"}
    response.read.assert_called_once_with(upstream.MAX_UPSTREAM + 1)
    conn.request.assert_called_once_with("GET", "/tasks/api/tickets?limit=20", None, {})
    conn.request.reset_mock()
    response.read.return_value = b'{"id":"receipt","author":"hidden"}'
    prepared = registry.prepare_write(
        "ticket.comment.create", {"key": "NM-1", "body": "Hi"}
    )
    assert registry.execute_write(prepared) == {"id": "receipt"}
    method, path, body, headers = conn.request.call_args.args
    assert (method, path) == ("POST", "/tasks/api/tickets/NM-1/comments")
    assert headers == {
        "Content-Type": "application/json",
        "X-Neenmachine-Author": "agent",
    }
    assert json.loads(body) == {"body": "Hi"}


def test_improvement_projection_preserves_domain_bounds_and_denies_private_fields(
    registry, wire
):
    request, _ = wire
    before_doc = "b" * 6000
    after_doc = "a" * 6000
    diff_doc = "d" * 6000
    transitions = [
        {
            "id": i,
            "proposal_revision": 1,
            "actor": "agent",
            "operator_event_id": None,
            "from_state": "pending",
            "to_state": "review_ready",
            "target_revision_before": None,
            "target_revision_after": None,
            "memory_id": None,
            "memory_revision": None,
            "pr_number": None,
            "pr_url": None,
            "pr_head_sha": None,
            "review_verdict": None,
            "ci_state": None,
            "head_changed_after_review": False,
            "activation_scope": None,
            "audit_id": None,
            "result": "done",
            "detail": f"step-{i}",
            "rollback_of_id": None,
            "created_at": "2026-12-21T12:00:00+00:00",
            "private_note": "drop-me",
        }
        for i in range(1, 41)
    ]
    evidence = [
        {
            "id": f"COR-{i:03d}",
            "seq": i,
            "source": "operator_correction",
            "confirmed": True,
            "event_id": f"ev-{i}",
            "channel": "web",
            "event_at": "2026-12-21T12:00:00+00:00",
            "actor": "operator",
            "area": "code",
            "severity": "medium",
            "class_key": f"k-{i}",
            "summary": f"sum-{i}",
            "expected": f"exp-{i}",
            "state": "linked",
            "linked_proposals": ["IMP-001"],
            "created_at": "2026-12-21T12:00:00+00:00",
            "terminal_at": None,
            "raw_transcript": "SECRET-TRANSCRIPT",
        }
        for i in range(1, 36)
    ]
    request.side_effect = [
        (
            200,
            {
                "id": "IMP-001",
                "seq": 1,
                "revision": 1,
                "state": "pending",
                "target_kind": "skill",
                "target_name": "review",
                "title": "Bounded document test",
                "rationale": "Preserve exact domain bounds.",
                "expected_benefit": "Accurate review.",
                "before_document": before_doc,
                "before_truncated": False,
                "after_document": after_doc,
                "after_truncated": False,
                "diff": diff_doc,
                "diff_truncated": False,
                "base_revision": "r0",
                "content_hash": "h1",
                "risk": "low",
                "risk_notes": "",
                "checks": [],
                "privacy_check": "passed",
                "rollback_plan": "Restore r0.",
                "approval_command": "approve IMP-001 r1",
                "evidence": evidence,
                "evidence_truncated": False,
                "batch": None,
                "pr": None,
                "memory": None,
                "transitions": transitions,
                "transitions_truncated": False,
                "transitions_next_before": None,
                "created_at": "2026-12-21T12:00:00+00:00",
                "updated_at": "2026-12-21T12:00:00+00:00",
                "raw_transcript": "LEAKED-TOP",
                "author": "private-operator",
                "unknown_future": "drop-me",
            },
        )
    ]

    result = registry.query("improvement.get", {"id": "IMP-001"})
    assert "error" not in result, result
    assert "raw_transcript" not in result
    assert "author" not in result
    assert "unknown_future" not in result
    assert result["before_document"] == before_doc
    assert result["before_truncated"] is False
    assert result["after_document"] == after_doc
    assert result["after_truncated"] is False
    assert result["diff"] == diff_doc
    assert result["diff_truncated"] is False
    assert len(result["transitions"]) == 40
    assert result["transitions_truncated"] is False
    assert result["transitions_next_before"] is None
    assert all("private_note" not in t for t in result["transitions"])
    assert len(result["evidence"]) == 35
    assert result["evidence_truncated"] is False
    assert all("raw_transcript" not in e for e in result["evidence"])


def test_improvement_projection_does_not_silently_truncate_under_24k(registry, wire):
    request, _ = wire
    before_doc = "x" * 6000
    transitions = [{"id": i, "detail": f"s-{i}"} for i in range(1, 36)]
    request.side_effect = [
        (
            200,
            {
                "id": "IMP-002",
                "before_document": before_doc,
                "before_truncated": False,
                "transitions": transitions,
                "transitions_truncated": False,
                "transitions_next_before": None,
                "author": "private",
            },
        )
    ]
    result = registry.query("improvement.get", {"id": "IMP-002"})
    assert "error" not in result, result
    assert "author" not in result
    assert len(result["before_document"]) == 6000
    assert result["before_truncated"] is False
    assert len(result["transitions"]) == 35
    assert result["transitions_truncated"] is False


def test_improvement_projection_fails_closed_above_domain_bounds_and_matches_constants(
    registry, wire
):
    from nm_svc_agent import improvements as imp

    assert reg._IMPROVEMENT_DOCUMENT_BYTES == {
        "before_document": imp.MAX_DOCUMENT_BYTES,
        "after_document": imp.MAX_DOCUMENT_BYTES,
        "diff": imp.MAX_DIFF_BYTES,
    }
    assert reg._IMPROVEMENT_LIST_LIMITS == {
        "proposals": imp.MAX_PAGE_LIMIT,
        "corrections": imp.MAX_PAGE_LIMIT,
        "batches": imp.MAX_PAGE_LIMIT,
        "evidence": imp.MAX_EVIDENCE_ITEMS,
        "transitions": imp.MAX_TRANSITION_ITEMS,
        "items": imp.MAX_BATCH_ITEMS,
        "checks": imp.MAX_CHECKS_ITEMS,
        "linked_proposals": imp.MAX_LINKED_PROPOSALS,
    }

    request, _ = wire
    request.side_effect = [
        (200, {"id": "IMP-003", "before_document": "x" * (imp.MAX_DOCUMENT_BYTES + 1)}),
        (
            200,
            {
                "id": "IMP-003",
                "transitions": [{"id": i} for i in range(imp.MAX_TRANSITION_ITEMS + 1)],
            },
        ),
        (200, {"id": "IMP-003", "transitions": [], "transitions_truncated": False}),
    ]
    assert registry.query("improvement.get", {"id": "IMP-003"}) == {
        "error": "result_too_large"
    }
    assert registry.query("improvement.get", {"id": "IMP-003"}) == {
        "error": "result_too_large"
    }
    paged = registry.query(
        "improvement.get", {"id": "IMP-003", "transitions_before": 6}
    )
    assert paged == {"id": "IMP-003", "transitions": [], "transitions_truncated": False}
    assert (
        request.call_args.args[2]
        == "/improvements/proposals/IMP-003?transitions_before=6"
    )


def test_mcp_improvement_query_respects_narrow_result_cap_without_relaxing_other_routes(
    manifests, wire
):
    from fastapi.testclient import TestClient
    from nm_svc_agent.tools import MCP_PATH, NM_QUERY, Tools

    request, _ = wire
    # 30 KiB bounded improvement detail (> 24 KiB generic cap, well within 256 KiB improvement cap)
    request.side_effect = [
        (
            200,
            {
                "id": "IMP-001",
                "before_document": "b" * 12000,
                "before_truncated": False,
                "after_document": "a" * 12000,
                "after_truncated": False,
                "diff": "d" * 6000,
                "diff_truncated": False,
                "author": "private",
            },
        ),
        # Non-improvement route still fails at the 24 KiB generic cap.
        (200, {"items": [{"title": "x" * 4000}] * 7}),
    ]

    tools = Tools(manifests)
    headers = tools.begin_main("c", None)[0]["headers"]
    app = FastAPI()
    app.post(MCP_PATH)(tools.endpoint)
    with TestClient(app, headers=headers) as client:
        r1 = client.post(
            MCP_PATH,
            json={
                "id": 1,
                "jsonrpc": "2.0",
                "method": "tools/call",
                "params": {
                    "name": NM_QUERY,
                    "arguments": {
                        "resource": "improvement.get",
                        "params": {"id": "IMP-001"},
                    },
                },
            },
        ).json()["result"]
        assert r1["isError"] is False
        body1 = json.loads(r1["content"][0]["text"])
        assert "author" not in body1
        assert len(body1["before_document"]) == 12000
        assert len(body1["after_document"]) == 12000
        assert len(body1["diff"]) == 6000

        r2 = client.post(
            MCP_PATH,
            json={
                "id": 2,
                "jsonrpc": "2.0",
                "method": "tools/call",
                "params": {
                    "name": NM_QUERY,
                    "arguments": {
                        "resource": "ticket.get",
                        "params": {"key": "NM-1"},
                    },
                },
            },
        ).json()["result"]
        assert r2["isError"] is True
        assert (
            json.loads(r2["content"][0]["text"])["error"]["code"] == "result_too_large"
        )
