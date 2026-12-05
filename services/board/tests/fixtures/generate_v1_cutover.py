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
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory

from nm_svc_board import semantic, storage
from nm_svc_board.model import Author, BoardError
from test_board import arrow, frame, freedraw, rectangle, text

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

    generate_collisions()


COLLISION_PARTS = (
    "left:node",
    "left:node-label",
    "area:container",
    "area:title",
    "wire:connection",
    "wire:connection-label",
    "standalone:text",
)


def generate_collisions():
    source = HEADER + (
        'container area "Area" direction down in root\n'
        'node left "Longer wide label for density" shape box in area\n'
        'node right "Longer wide label for density" shape box in area\n'
        'text standalone "Caption" in area\n'
        'group pair "Pair" members left,right\n'
        'connect wire left -> right label "sync"\n'
    )
    for case in (*COLLISION_PARTS, "group", "combined"):
        ident, version = apply(f"id collision {case}", source)
        namespace = f"m_{ident}"
        seed = f"{ident}\0{namespace}\0"
        group = "g_" + sha256(f"{seed}{namespace}:pair".encode()).hexdigest()[:40]
        if case in COLLISION_PARTS:
            occupied = "e_" + sha256(f"{seed}{case}\x000".encode()).hexdigest()[:40]
            human = [rectangle(occupied)]
        elif case == "group":
            human = [rectangle("human", groupIds=[group])]
        else:
            human = collision_scene(seed, namespace, group)
        storage.save_human(ident, version, human, HUMAN)


def collision_scene(seed, namespace, group):
    def eid(part, probe=0):
        return "e_" + sha256(f"{seed}{part}\0{probe}".encode()).hexdigest()[:40]

    owner, label, parent, link = map(eid, COLLISION_PARTS[:3] + ("wire:connection",))
    endpoint = eid("right:node")
    group_probe = (
        "g_" + sha256(f"{seed}{namespace}:pair\x001".encode()).hexdigest()[:40]
    )
    return [
        frame(parent, x=900, width=520, height=260),
        rectangle(
            owner,
            x=920,
            frameId=parent,
            groupIds=[group],
            boundElements=[
                {"id": label, "type": "text"},
                {"id": link, "type": "arrow"},
            ],
        ),
        text(label, "Human", x=920, frameId=parent, containerId=owner),
        rectangle(
            endpoint,
            x=1250,
            y=70,
            frameId=parent,
            groupIds=[group],
            boundElements=[{"id": link, "type": "arrow"}],
        ),
        arrow(
            link,
            x=1020,
            y=40,
            width=230,
            points=[[0, 0], [230, 60]],
            frameId=parent,
            startBinding={"elementId": owner, "focus": 0, "gap": 1, "fixedPoint": None},
            endBinding={
                "elementId": endpoint,
                "focus": 0,
                "gap": 1,
                "fixedPoint": None,
            },
        ),
        # The same string as the human group ID is legal as an element ID.
        rectangle(group, x=1460, groupIds=[group_probe]),
        # Occupied only in the opposite domain: do not needlessly move these IDs.
        rectangle(eid("left:node", 1), x=1590, groupIds=[eid("area:title")]),
        rectangle(eid("wire:connection-label"), x=1720),
    ]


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
