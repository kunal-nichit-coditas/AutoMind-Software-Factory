"""Inline reasoning that open-weight models put in their replies (<think>, <thought>, ...), and its removal.

Used by the usage proxy (so every client, Aider included, gets clean replies) and by the role asks.
"""
import re

REASONING_TAGS = "think|thinking|thought|reasoning"
_CLOSED_BLOCK = re.compile(rf"<({REASONING_TAGS})>.*?</\1>", re.IGNORECASE | re.DOTALL)
_ANY_TAG = re.compile(rf"<({REASONING_TAGS})>", re.IGNORECASE)
_UNCLOSED_LEADING = re.compile(rf"\A\s*<({REASONING_TAGS})>.*?(?:\n\s*\n|\Z)", re.IGNORECASE | re.DOTALL)


def strip_reasoning(text: str) -> str:
    """Remove inline reasoning (<think>, <thinking>, <thought>, <reasoning>) that open-weight models emit.

    A reply that starts with an unclosed tag loses everything up to the first blank line, but only
    when something follows; otherwise the text is kept rather than returning an empty reply.
    """
    cleaned = _CLOSED_BLOCK.sub("", text)
    unclosed = _UNCLOSED_LEADING.sub("", cleaned, count=1)
    if unclosed.strip():
        cleaned = unclosed
    return cleaned.strip()


def has_reasoning(text: str) -> bool:
    """True when the text contains an opening reasoning tag."""
    return _ANY_TAG.search(text) is not None
