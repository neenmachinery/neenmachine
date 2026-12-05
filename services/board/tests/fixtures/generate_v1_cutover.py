"""Regenerate the synthetic cutover fixture using the detached 870508b worktree.

From that worktree, set PYTHONPATH=services/board/src:services/board/tests:core/src
and run this script with the absolute destination path as its only argument.
"""

import gzip
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from nm_svc_board import semantic, storage
from nm_svc_board.model import Author, BoardError
from test_board import freedraw, rectangle, text

HEADER = "format board/v1\n"
NOTE = 'node n "works" shape box in root\n'
HUMAN, AGENT = Author("human"), Author("agent", kind="agent")


def apply(title, source, human=()):
    board = storage.create_board(title, HUMAN)
    ident, version = board["id"], board["version"]
    if human:
        version = storage.save_human(ident, version, list(human), HUMAN)["version"]
    handoff = storage.handoff(ident, version, HUMAN)
    turn = handoff["turn"]["turn_id"]
    version = storage.claim(ident, turn, handoff["version"], AGENT)["version"]
    result = storage.apply_structure(ident, version, turn, source, "synthetic", AGENT)
    assert result["layout"]["elements"]
    return ident, storage.finish(ident, turn, result["version"], "done", AGENT)[
        "version"
    ]


def rejected(source, code):
    try:
        apply("rejected", source)
    except BoardError as exc:
        assert exc.body["code"] == code, exc.body
    else:
        raise AssertionError(f"expected {code}")


def generate():
    source = HEADER + NOTE
    edge = source + "#" + "q" * (256 * 1024 - len(source) - 1)
    apply("testing", edge)
    rejected(edge + "q", "board_too_large")
    for count in (41, 200):
        raw = HEADER + "".join(
            f'node n{i} "{"a" * 500}" shape box in root\n' for i in range(count)
        )
        assert len(semantic.parse(raw)["items"]) == count
        rejected(raw, "layout_quality_failed")
    # Reset the synthetic database so the fixture has only successful boards.
    with storage._transaction(write=True) as db:
        db.execute("DELETE FROM boards WHERE title='rejected'")
    mixed_count = [rectangle(f"r{i}", width=12, height=12) for i in range(999)]
    mixed_count.append(freedraw("stroke", pressures=[0.3, 0.8], simulatePressure=False))
    apply("combined count", source, mixed_count)
    dense = [text(f"t{i}", ("a" * 49 + "\n") * 100, x=0, y=0) for i in range(4)]
    apply("combined text", source, dense)
    ident, version = apply("placement", source)
    storage.save_human(
        ident,
        version,
        [rectangle("left", x=0, y=0), rectangle("right", x=3850, y=0)],
        HUMAN,
    )
    group_ids = [f"g{i:063}" for i in range(29)]
    wide = [
        rectangle(f"r{i}", width=12, height=12, groupIds=group_ids) for i in range(930)
    ]
    assert len(storage._json(wide).encode()) == 2_097_041
    apply("combined bytes", source, wide)
    pair = HEADER + 'node n0 "ok" shape box in root\nnode n1 "yes" shape box in root\n'
    apply(
        "connection limit",
        pair + "".join(f"connect a{i} n0 -> n1\n" for i in range(300)),
    )
    apply(
        "overlapping groups",
        pair + "".join(f'group g{i} "{"🧪" * 500}" members n0,n1\n' for i in range(50)),
    )
    apply("labeled connection", pair + 'connect a n0 -> n1 label "go"\n')
    apply("unicode", HEADER + 'node n "🧪 𐐷 😀" shape box in root\n')
    points = [[0, 0]] * 19_999 + [[100, 60]]
    apply(
        "combined points",
        pair + "connect a n0 -> n1",
        [freedraw(f"f{i}", points=points) for i in range(5)],
    )
    ident, version = apply(
        "style changes",
        HEADER + f'node n "{"word " * 12}" shape box in root\n',
        human_style(16),
    )
    storage.save_human(ident, version, human_style(24), HUMAN)


def human_style(size):
    return [
        rectangle("r1", x=0, y=0),
        rectangle("r2", x=0, y=120),
        text("t", "font", x=0, y=60, fontSize=size),
    ]


def main(destination):
    cwd = Path.cwd()
    assert Path(semantic.__file__).is_relative_to(cwd / "services/board/src")
    assert Path(storage.__file__).is_relative_to(cwd / "services/board/src")
    assert subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip() == (
        "870508ba408d729a130046415006ccee7abb50e1"
    )
    with TemporaryDirectory() as work:
        os.environ["NM_DATA_DIR"] = work
        storage.initialize()
        generate()
        with closing(sqlite3.connect(Path(work) / "board/board.db")) as db:
            db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        destination.write_bytes(
            gzip.compress((Path(work) / "board/board.db").read_bytes(), mtime=0)
        )


if __name__ == "__main__":
    main(Path(sys.argv[1]).resolve())
