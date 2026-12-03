"""Board-owned identity for compiled semantic Excalidraw elements."""

from hashlib import sha256

_AGENT_ID_PREFIX = "__nm_board_agent__"


def semantic_identity(board_id: str, semantic_id: str, role: str) -> dict:
    """Return the reserved ID and ownership metadata for one compiled element."""
    digest = sha256(f"{board_id}\0{semantic_id}\0{role}".encode()).hexdigest()[:40]
    return {
        "id": f"{_AGENT_ID_PREFIX}{digest}",
        "customData": {
            "board": {
                "owner": "agent",
                "semanticId": semantic_id,
                "role": role,
            }
        },
    }


def is_reserved_agent_id(identifier: object) -> bool:
    return isinstance(identifier, str) and identifier.startswith(_AGENT_ID_PREFIX)
