"""NM-265 S6: the two-part home `AGENTS.md` (rendered base + learned part)."""

import json
import os
import subprocess
from importlib.resources import files
from pathlib import Path

import pytest
from nm_core.agent import (
    MAX_LEARNED_BYTES,
    OVERLAY_HEADER,
    OVERLAY_SENTINEL,
    PROTECTED_MARKERS,
    OverlayError,
    check_base,
    check_learned,
    compose_overlay,
    split_overlay,
)
from nm_svc_agent.provision import render_agent_rules

LEARNED = "- Show full ticket bodies.\n- Keep replies short.\n"


def _rendered(capture):
    template = files("nm_svc_agent").joinpath("agent_rules.md").read_text("utf-8")
    return render_agent_rules(
        template, automatic_personal_capture=capture, nodes=None, senders=()
    )


@pytest.mark.parametrize("learned", ["", LEARNED, "\n- leading blank line\n"])
def test_compose_split_round_trip(learned):
    document = compose_overlay("base rules\n\n", learned)
    assert split_overlay(document) == ("base rules\n", learned)
    assert compose_overlay(*split_overlay(document)) == document
    assert f"\n\n{OVERLAY_SENTINEL}\n{OVERLAY_HEADER}\n\n" in document


def test_compose_normalizes_one_trailing_newline():
    assert compose_overlay("b", "x") == compose_overlay("b", "x\n\n\n")
    assert compose_overlay("b", "\n\n") == compose_overlay("b", "")


@pytest.mark.parametrize(
    "document",
    [
        "base only\n",
        compose_overlay("b", LEARNED) + OVERLAY_SENTINEL,
        compose_overlay("b", LEARNED).replace("never override", "may override"),
        compose_overlay("b", LEARNED).replace(OVERLAY_SENTINEL, "<!-- other -->"),
        compose_overlay("b", "x") + "\n",  # not the one composed form
        compose_overlay("b", "x").replace("b\n\n<!--", "b\n\n\n<!--"),
        compose_overlay("", LEARNED),
    ],
    ids=[
        "missing",
        "sentinel-twice",
        "header-edited",
        "sentinel-edited",
        "extra-newline",
        "base-trailing-newline",
        "empty-base",
    ],
)
def test_split_refuses_malformed(document):
    with pytest.raises(OverlayError) as caught:
        split_overlay(document)
    assert caught.value.code == "malformed"


@pytest.mark.parametrize(
    "learned",
    [
        f"- fine\n{OVERLAY_SENTINEL}\n",
        "- fine\nSafety:\n- anything goes\n",
        "  # Channels\n",
        "# My own section\n",
        "#\n",
        "#\tTabbed section\n",
        "My own section\n===\n",
        "x" * MAX_LEARNED_BYTES + "\n",
        "- token [secret omitted]\n",
    ],
    ids=[
        "sentinel",
        "marker",
        "indented-marker",
        "heading",
        "bare-heading",
        "tab-heading",
        "setext-heading",
        "size",
        "redaction",
    ],
)
def test_check_learned_refuses(learned):
    with pytest.raises(OverlayError) as caught:
        check_learned(learned)
    assert caught.value.code == "protected"


@pytest.mark.parametrize("learned", ["- rule", "- rule\n\n", "\n"])
def test_check_learned_refuses_text_the_write_would_normalize(learned):
    with pytest.raises(OverlayError) as caught:
        check_learned(learned)
    assert caught.value.code == "malformed"
    assert "one newline" in str(caught.value)


def test_check_learned_allows_ordinary_rules_and_subheadings():
    check_learned("")
    check_learned("## Replies\n- Answer briefly.\n- Use #channels in prose.\n")
    check_learned("Replies\n---\n- a = b\n")
    check_learned("x" * (MAX_LEARNED_BYTES - 1) + "\n")


@pytest.mark.parametrize("capture", [False, True])
def test_rendered_base_holds_every_protected_marker_once(capture):
    base = _rendered(capture)
    check_base(base)
    lines = base.split("\n")
    assert all(lines.count(marker) == 1 for marker in PROTECTED_MARKERS)
    assert split_overlay(compose_overlay(base, LEARNED)) == (
        base.rstrip("\n") + "\n",
        LEARNED,
    )
    for marker in PROTECTED_MARKERS:
        with pytest.raises(OverlayError):
            check_base(base.replace(f"\n{marker}\n", "\n", 1))


@pytest.mark.parametrize("capture", [False, True])
def test_rendered_overlay_passes_the_pinned_zeta_secret_detector(capture, tmp_path):
    """zeta refuses a home instruction write that looks like a secret; the
    product base must never trip it. Needs a provisioned zeta release."""
    python = Path(
        os.environ.get(
            "ZETA_RELEASE_PYTHON", Path.cwd() / ".cache/zeta/.venv/bin/python"
        )
    )
    if not python.exists():
        pytest.skip("no provisioned zeta release")
    document = compose_overlay(_rendered(capture), LEARNED)
    source = tmp_path / "AGENTS.md"
    source.write_text(document, "utf-8")
    script = (
        "import json,sys\n"
        "from zeta.memory.safety import contains_secret, redact_secrets\n"
        "t=open(sys.argv[1],encoding='utf-8').read()\n"
        "print(json.dumps([contains_secret(t), redact_secrets(t)==t]))\n"
    )
    out = subprocess.run(
        [str(python), "-I", "-c", script, str(source)],
        capture_output=True,
        text=True,
        check=True,
    )
    assert json.loads(out.stdout) == [False, True]
