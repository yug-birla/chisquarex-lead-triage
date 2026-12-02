"""Conservative message normalization and fingerprint for exact deduplication (plan §5.8)."""

from __future__ import annotations

import hashlib
import unicodedata


def normalize_message(raw_text: str) -> str:
    """NFC, unify line endings, trim, collapse whitespace runs, case-fold.

    Deliberately conservative: punctuation and word order are preserved, so two different
    inquiries never collide merely because they share an email address.
    """
    text = unicodedata.normalize("NFC", raw_text).replace("\r\n", "\n").replace("\r", "\n")
    return " ".join(text.split()).casefold()


def message_fingerprint(raw_text: str) -> str:
    return hashlib.sha256(normalize_message(raw_text).encode("utf-8")).hexdigest()
