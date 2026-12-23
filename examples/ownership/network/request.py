"""Shared request component used by both login and sync flows."""


def request(x: int) -> int:
    """Generic request entry; this body intentionally says nothing about a caller's purpose."""
    return x
