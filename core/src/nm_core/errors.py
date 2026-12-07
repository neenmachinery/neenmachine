"""Errors whose message is safe to store in run receipts and logs."""


class SafeError(Exception):
    """Raise only with a message free of secrets, tokens, URLs, and personal data."""
