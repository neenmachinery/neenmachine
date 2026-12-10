import json
import logging
import re
import sqlite3
from contextlib import closing
from hashlib import sha256
from io import BytesIO
from zipfile import ZipFile

import pytest
from fastapi.testclient import TestClient
from nm_svc_artifacts import app as artifacts_app

_PAGES = "/artifacts/api/pages"
_ORIGIN = "https://pages.test:10000"


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("NM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("NM_PAGES_ORIGIN", _ORIGIN)
    monkeypatch.delenv("NM_ARTIFACTS_DIR", raising=False)
    return tmp_path


@pytest.fixture
def client(env):
    with TestClient(artifacts_app.app, raise_server_exceptions=False) as client:
        yield client


def zipped(*entries):
    file = BytesIO()
    with ZipFile(file, "w") as archive:
        for path, body in entries:
            archive.writestr(path, body)
    return {"file": ("bundle.zip", file.getvalue())}


def lesson(word, *, title="Lesson", caption="spoken", extra=()):
    manifest = {"schema": 1, "title": title, "subtitle": "about shears"}
    return zipped(
        ("index.html", f"<h1>{title}</h1><p>{word}</p>"),
        ("page.json", json.dumps(manifest)),
        ("media/clip.VTT", f"WEBVTT\n\n01:12.000 --> 01:15.000\n{caption}\n"),
        *extra,
    )


def search(client, q):
    response = client.get(_PAGES, params={"q": q})
    assert response.status_code == 200, response.text
    return [(page["id"], page["match"]["at"]) for page in response.json()]


def rows(env):
    """(snapshot, is page row) of every search row, and the current snapshots."""
    with closing(sqlite3.connect(env / "artifacts" / "artifacts.db")) as db:
        text = db.execute(
            "SELECT snapshot_id, at IS NULL FROM page_text ORDER BY 1, 2"
        ).fetchall()
        current = {
            row[0] for row in db.execute("SELECT current_snapshot_id FROM pages")
        }
    return text, current


def assert_exact(env):
    """One page row and one caption row for each current snapshot, nothing else."""
    text, current = rows(env)
    assert sorted(text) == sorted((s, flag) for s in current for flag in (0, 1))


def test_search_finds_body_and_caption_words_but_not_scripts(client, env):
    deep = "<div>" + "<span>filler</span>" * 6000 + "</div>"  # over 100 KiB of markup
    id = client.post(
        _PAGES,
        files=zipped(
            ("index.html", f"{deep}<p>needle</p><script>secretcode()</script>"),
            ("a.vtt", "WEBVTT\n\n00:01:12.500 --> 00:01:15.000\nthe eigenvalue\n"),
        ),
    ).json()["id"]
    assert search(client, "eigenval") == [(id, 72)]
    assert search(client, "needle") == [(id, None)]
    assert search(client, "secretcode") == []
    assert_exact(env)


def test_index_follows_replace_restore_delete_version_and_revoke(client, env):
    id = client.post(_PAGES, files=lesson("firstword", caption="oldcaption")).json()[
        "id"
    ]
    other = client.post(_PAGES, files=lesson("unrelated")).json()["id"]
    url = f"{_PAGES}/{id}"
    assert client.put(url, files=lesson("secondword")).status_code == 200
    assert search(client, "firstword") == [] and search(client, "oldcaption") == []
    assert search(client, "secondword") == [(id, None)]
    assert_exact(env)

    restored = client.post(f"{url}/versions/1/restore", json={"if_current": 2})
    assert restored.status_code == 200, restored.text
    assert search(client, "firstword") == [(id, None)]
    assert search(client, "oldcaption") == [(id, 72)]
    assert search(client, "secondword") == []
    assert_exact(env)

    before = rows(env)
    assert client.delete(f"{url}/versions/2").status_code == 204
    assert rows(env) == before

    assert client.delete(url).status_code == 204
    assert search(client, "firstword") == []
    assert search(client, "unrelated") == [(other, None)]
    assert_exact(env)


def test_title_ranks_first_one_match_per_page_and_no_token(client):
    body_only = client.post(
        _PAGES, files=lesson("shears shears shears", title="Other", caption="shears")
    ).json()["id"]
    titled = client.post(_PAGES, files=lesson("nothing", title="Shears")).json()["id"]
    response = client.get(_PAGES, params={"q": "shear"})
    assert [page["id"] for page in response.json()] == [titled, body_only]
    with closing(
        sqlite3.connect(artifacts_app.api.state.storage.root.parent / "artifacts.db")
    ) as db:
        tokens = [row[0] for row in db.execute("SELECT token FROM page_snapshots")]
    assert tokens and not any(token in response.text for token in tokens)
    match = response.json()[1]["match"]
    assert all(set(part) == {"text", "hit"} for part in match["snippet"])
    assert any(part["hit"] for part in match["snippet"])


def test_forged_marks_and_markup_stay_plain_text(client):
    title = "Tricky \ue000x\ue001"
    client.post(
        _PAGES,
        files=lesson("<b>bold</b> &lt;i&gt;literal&lt;/i&gt; zebra", title=title),
    )
    (page,) = client.get(_PAGES, params={"q": "zebra"}).json()
    assert [p["text"] for p in page["match"]["snippet"] if p["hit"]] == ["zebra"]
    assert "<i>literal</i>" in "".join(p["text"] for p in page["match"]["snippet"])
    (page,) = client.get(_PAGES, params={"q": "tricky"}).json()
    assert [p["text"] for p in page["match"]["snippet"] if p["hit"]] == ["Tricky"]


def snippet(client, q):
    (page,) = client.get(_PAGES, params={"q": q}).json()
    return page["match"]["snippet"]


def test_snippet_keeps_zero_width_joiners_inside_an_emoji(client):
    family = "\U0001f468\u200d\U0001f469\u200d\U0001f467"
    client.post(_PAGES, files=lesson(f"the {family} \u200dzszwj\u200b family"))
    text = "".join(part["text"] for part in snippet(client, "zszwj"))
    assert family in text, ascii(text)
    assert "\u200b" not in text and "\u200dz" not in text


def test_snippet_does_not_repeat_the_heading_that_is_the_title(client):
    client.post(_PAGES, files=lesson("the marmalade jar", title="Zebrafish atlas"))
    text = "".join(part["text"] for part in snippet(client, "marmalade"))
    assert "Zebrafish" not in text, text
    # the heading's words still find the page, through its title
    assert len(search(client, "zebrafish")) == 1


def test_snippet_starts_near_the_hit_after_a_long_unbroken_word(client):
    word = "Supercalifragilistic" * 5
    client.post(_PAGES, files=lesson(f"a b {word} marmalade after"))
    parts = snippet(client, "marmalade")
    first = next(n for n, part in enumerate(parts) if part["hit"])
    lead = "".join(part["text"] for part in parts[:first])
    assert len(lead) <= 40 and lead.startswith("…"), lead
    assert parts[first]["text"] == "marmalade"


@pytest.mark.parametrize("q", ["a\x00b", "x\u200bx"])
def test_hostile_queries_answer_200(client, q):
    client.post(_PAGES, files=lesson("ab xx"))
    assert client.get(_PAGES, params={"q": q}).status_code == 200


def test_without_q_the_list_is_unchanged(client):
    client.post(_PAGES, files=lesson("word"))
    listed = client.get(_PAGES).json()
    assert client.get(_PAGES, params={"q": "  "}).json() == listed
    assert "match" not in listed[0]
    assert client.get(_PAGES, params={"q": "x" * 201}).status_code == 422


def test_previous_release_on_new_schema_then_startup_sync(env, caplog):
    """The previous release (main) writes without knowing page_text; startup makes it exact."""
    with TestClient(artifacts_app.app) as client:
        replaced = client.post(_PAGES, files=lesson("beforereplace")).json()["id"]
        revoked = client.post(_PAGES, files=lesson("revokedword")).json()["id"]
        broken = client.post(_PAGES, files=lesson("brokenword")).json()["id"]
    db_path = env / "artifacts" / "artifacts.db"
    vtt = b"WEBVTT\n\n00:03.000 --> 00:04.000\nnewcaption\n"
    with closing(sqlite3.connect(db_path)) as db:
        db.execute("PRAGMA foreign_keys=ON")

        def snapshot(id, html):
            db.execute(
                "INSERT INTO page_snapshots (id, token, created_at) VALUES (?, ?, 'now')",
                (id, id[0] * 43),
            )
            for path, body in (("index.html", html), ("c.vtt", vtt)):
                db.execute(
                    """INSERT INTO page_assets (snapshot_id, path, mime, size, sha256)
                       VALUES (?, ?, 'text/html', ?, ?)""",
                    (id, path, len(body), sha256(body).hexdigest()),
                )

        # Blobs the previous release would have written.
        storage_root = env / "artifacts" / "blobs"
        for body in (b"<p>afterreplace</p>", b"<p>madebefore</p>", vtt):
            path = (
                storage_root / sha256(body).hexdigest()[:2] / sha256(body).hexdigest()
            )
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(body)
        # The previous release's replace: a new snapshot, then delete the old one.
        (old,) = db.execute(
            "SELECT current_snapshot_id FROM pages WHERE id = ?", (replaced,)
        ).fetchone()
        snapshot("prev", b"<p>afterreplace</p>")
        db.execute(
            "UPDATE pages SET current_snapshot_id = 'prev', updated_at = 'now' WHERE id = ?",
            (replaced,),
        )
        db.execute("DELETE FROM page_snapshots WHERE id = ?", (old,))
        # The previous release's revoke: the page row, then its current snapshot.
        (current,) = db.execute(
            "SELECT current_snapshot_id FROM pages WHERE id = ?", (revoked,)
        ).fetchone()
        db.execute("DELETE FROM pages WHERE id = ?", (revoked,))
        db.execute("DELETE FROM page_snapshots WHERE id = ?", (current,))
        # The previous release's create.
        snapshot("new", b"<p>madebefore</p>")
        db.execute(
            """INSERT INTO pages (id, title, current_snapshot_id, created_at, updated_at)
               VALUES ('made', 'made before', 'new', 'now', 'now')"""
        )
        # A page whose text cannot be read: its caption blob is gone, and its rows too.
        (broken_snapshot,) = db.execute(
            "SELECT current_snapshot_id FROM pages WHERE id = ?", (broken,)
        ).fetchone()
        db.execute("DELETE FROM page_text WHERE snapshot_id = ?", (broken_snapshot,))
        (broken_vtt,) = db.execute(
            "SELECT sha256 FROM page_assets WHERE snapshot_id = ? AND path LIKE '%.VTT'",
            (broken_snapshot,),
        ).fetchone()
        db.commit()
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
    (storage_root / broken_vtt[:2] / broken_vtt).unlink()

    with (
        caplog.at_level(logging.ERROR),
        TestClient(artifacts_app.app) as client,
    ):
        assert search(client, "beforereplace") == []
        assert search(client, "afterreplace") == [(replaced, None)]
        assert sorted(search(client, "newcaption")) == sorted(
            [(replaced, 3), ("made", 3)]
        )
        assert search(client, "madebefore") == [("made", None)]
        assert search(client, "revokedword") == []
        assert search(client, "brokenword") == []
        assert re.search(rf"Cannot index the text of page {broken}", caplog.text)
    text, current = rows(env)
    current.discard(broken_snapshot)
    assert sorted(text) == sorted((s, flag) for s in current for flag in (0, 1))
