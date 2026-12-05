"""Board-owned identity for compiled semantic Excalidraw elements."""

_AGENT_ID_PREFIX = "__nm_board_agent__"


def is_reserved_agent_id(identifier: object) -> bool:
    return isinstance(identifier, str) and identifier.startswith(_AGENT_ID_PREFIX)
