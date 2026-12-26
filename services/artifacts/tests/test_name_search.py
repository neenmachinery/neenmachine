"""Search everywhere matches casefold(name) substrings through the name index."""

from contextlib import closing

import pytest
from fastapi.testclient import TestClient
from nm_core.db import connect
from nm_svc_artifacts import app as artifacts_app

_API = "/artifacts/api"
_FILES = f"{_API}/files"

# Case folding that changes length or differs from lower(), and the LIKE and GLOB wildcards.
_NAMES = [
    "Straße.txt",
    "STRASSE.md",
    "ﬁle.txt",
    "FILE.log",
    "İstanbul.csv",
    "ΣΑΣ.md",
    "σας.txt",
    "ǅungla.txt",
    "a*b.txt",
    "c?d.txt",
    "e[f]g.txt",
    "100%_x.txt",
    "back\\slash.txt",
    "plain.html",
    "PLAIN.ZIP",
]
_QUERIES = [
    "s",
    "ss",
    "SS",
    "ß",
    "strasse",
    "fi",
    "ﬁle",
    "file",
    "i̇s",
    "σ",
    "σασ",
    "ǆ",
    "*",
    "a*b",
    "?",
    "c?d",
    "[",
    "[f]",
    "e[f]g",
    "%",
    "_x",
    "0%_",
    "\\",
    "k\\s",
    ".txt",
    "plain",
    "missing",
]


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setenv("NM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("NM_PAGES_ORIGIN", "https://pages.test:10000")
    monkeypatch.delenv("NM_ARTIFACTS_DIR", raising=False)
    with TestClient(artifacts_app.app) as client:
        yield client


def folder(client, name, parent_id=None):
    response = client.post(
        f"{_API}/folders", json={"name": name, "parent_id": parent_id}
    )
    assert response.status_code == 201, response.text
    return response.json()


def upload(client, name, folder_id=None):
    response = client.post(
        _FILES,
        params={"folder": folder_id} if folder_id else {},
        files={"file": (name, name.encode())},
    )
    assert response.status_code == 201, response.text
    return response.json()


def search(client, q, **params):
    """Every file and folder name a search everywhere returns, paging both to the end."""
    files, folders, offset = [], [], 0
    while True:
        response = client.get(
            _FILES,
            params={"folder": "", "everywhere": "1", "q": q, "offset": offset} | params,
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert len(body["folders"]) <= body["limit"]
        files += [item["name"] for item in body["items"]]
        folders += [item["name"] for item in body["folders"]]
        offset += body["limit"]
        if offset >= max(body["total"], body["folder_total"]):
            assert (len(files), len(folders)) == (body["total"], body["folder_total"])
            return sorted(files), sorted(folders)


def expected(names, q):
    return sorted(name for name in names if q.casefold() in name.casefold())


def assert_index_in_step():
    with closing(connect("artifacts")) as db:
        db.create_function("casefold", 1, str.casefold, deterministic=True)
        for table in ("files", "folders"):
            indexed = db.execute(f"SELECT id, name FROM {table}_name ORDER BY id")
            active = db.execute(
                f"SELECT rowid, casefold(name) FROM {table} WHERE deleted_at IS NULL ORDER BY rowid"
            )
            assert [tuple(row) for row in indexed] == [tuple(row) for row in active]
            # Raises when the FTS index does not match its content table.
            db.execute(
                f"INSERT INTO {table}_name_fts ({table}_name_fts) VALUES ('integrity-check')"
            )


def test_search_everywhere_matches_casefold_substrings(client):
    holder = folder(client, "holder")
    files, folders = [], ["holder"]
    for i, name in enumerate(_NAMES):
        files.append(upload(client, name, holder["id"] if i % 2 else None)["name"])
        folders.append(
            folder(client, name.replace(".", "-"), holder["id"] if i % 3 else None)[
                "name"
            ]
        )
    for q in _QUERIES + [q.upper() for q in _QUERIES]:
        assert search(client, q) == (expected(files, q), expected(folders, q)), q
    assert search(client, "l", publishable="1") == (["PLAIN.ZIP", "plain.html"], [])
    assert_index_in_step()


def test_name_index_follows_every_name_write(client):
    def check(files, folders):
        assert search(client, "report") == (sorted(files), sorted(folders))
        assert search(client, "re") == (
            sorted(n for n in files if "re" in n.casefold()),
            sorted(n for n in folders if "re" in n.casefold()),
        )
        assert_index_in_step()

    top = folder(client, "Reports")
    inner = folder(client, "old reports", top["id"])
    a = upload(client, "REPORT-a.txt", inner["id"])
    upload(client, "report-b.txt")
    check(["REPORT-a.txt", "report-b.txt"], ["Reports", "old reports"])

    # rename and move
    assert (
        client.patch(
            f"{_API}/folders/{inner['id']}", json={"name": "archive"}
        ).status_code
        == 200
    )
    assert (
        client.patch(
            f"{_API}/folders/{inner['id']}", json={"parent_id": None}
        ).status_code
        == 200
    )
    assert (
        client.patch(f"{_FILES}/{a['id']}", json={"folder_id": None}).status_code == 200
    )
    check(["REPORT-a.txt", "report-b.txt"], ["Reports"])

    # trash a file, then a folder with its contents
    file_batch = client.delete(f"{_FILES}/{a['id']}").json()["id"]
    check(["report-b.txt"], ["Reports"])
    assert (
        client.patch(
            f"{_API}/folders/{inner['id']}", json={"parent_id": top["id"]}
        ).status_code
        == 200
    )
    upload(client, "Report-c.txt", inner["id"])
    folder_batch = client.delete(f"{_API}/folders/{top['id']}").json()["id"]
    check(["report-b.txt"], [])

    # restore under a name taken meanwhile: the restored folder is renamed
    folder(client, "Reports")
    restored = client.post(f"{_API}/trash/{folder_batch}/restore").json()
    assert restored["name"] == "Reports (restored)"
    check(["report-b.txt", "Report-c.txt"], ["Reports", "Reports (restored)"])

    # purge removes the rows and their index entries
    assert client.delete(f"{_API}/trash/{file_batch}").status_code == 204
    check(["report-b.txt", "Report-c.txt"], ["Reports", "Reports (restored)"])
    again = client.delete(f"{_API}/folders/{top['id']}").json()["id"]
    assert client.delete(f"{_API}/trash/{again}").status_code == 204
    check(["report-b.txt"], ["Reports"])


def test_startup_rebuilds_a_missing_or_stale_index(monkeypatch, tmp_path):
    monkeypatch.setenv("NM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("NM_PAGES_ORIGIN", "https://pages.test:10000")
    monkeypatch.delenv("NM_ARTIFACTS_DIR", raising=False)
    with TestClient(artifacts_app.app) as client:
        kept = folder(client, "report kept")
        upload(client, "report.txt", kept["id"])
    # A release without the index, or a folders rebuild, leaves writes unindexed.
    with closing(connect("artifacts")) as db, db:
        db.execute("DROP TRIGGER folders_name_insert")
        db.execute("DROP TABLE files_name_fts")
        db.execute(
            """INSERT INTO folders (id, parent_id, name, created_at)
               VALUES ('f0', NULL, 'Report later', '2026-01-01T00:00:00Z')"""
        )
    with TestClient(artifacts_app.app) as client:
        assert search(client, "report") == (
            ["report.txt"],
            ["Report later", "report kept"],
        )
        assert_index_in_step()


@pytest.mark.parametrize("q", ["", "x", "report"])
def test_folder_listing_returns_every_child_folder(client, q):
    for i in range(60):
        folder(client, f"report {i:02d}")
    response = client.get(_FILES, params={"folder": "", "q": q, "limit": 1})
    body = response.json()
    if q == "report":
        # A search pages folders like files.
        assert (len(body["folders"]), body.get("folder_total")) == (1, 60)
    elif q:
        assert (body["folders"], body["folder_total"]) == ([], 0)
    else:
        # A folder listing keeps every child folder on each page: columns and pickers read them.
        assert (len(body["folders"]), body["folder_total"]) == (60, 60)
