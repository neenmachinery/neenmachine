from nm_core.errors import SafeError


class ImportRefused(SafeError):
    """An import the broker refuses; `code` is safe to return and never holds the value."""

    def __init__(self, code: str) -> None:
        super().__init__(f"import refused: {code}")
        self.code = code
