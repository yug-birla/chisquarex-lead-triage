"""Hostname normalization for extracted company domains (plan §9)."""

from __future__ import annotations

import ipaddress
import re

import idna

_SCHEME = re.compile(r"^[a-z][a-z0-9+.\-]*://", re.IGNORECASE)
_PORT = re.compile(r":\d+$")
_LABEL = re.compile(r"^(?!-)[a-z0-9-]{1,63}(?<!-)$")


def normalize_domain(value: str) -> str | None:
    """Return a lowercase ASCII (IDNA) hostname, or ``None`` if ``value`` is not a usable
    public-looking domain. Strips scheme, credentials, path, port, ``www.`` and trailing dot.

    IP literals, single-label hosts and numeric TLDs are rejected: website checks only target
    named company domains.
    """
    host = value.strip().lower()
    host = _SCHEME.sub("", host)
    host = re.split(r"[/?#]", host, maxsplit=1)[0]
    if "@" in host:
        host = host.rsplit("@", 1)[1]
    if host.startswith("[") or _is_ip(host):
        return None
    host = _PORT.sub("", host).rstrip(".")
    if host.startswith("www."):
        host = host[4:]
    if not host or _is_ip(host):
        return None
    try:
        ascii_host = idna.encode(host, uts46=True).decode("ascii")
    except idna.IDNAError:
        return None
    if len(ascii_host) > 253:
        return None
    labels = ascii_host.split(".")
    if len(labels) < 2 or not all(_LABEL.match(label) for label in labels):
        return None
    tld = labels[-1]
    if tld.isdigit() or len(tld) < 2 or not (tld.isalpha() or tld.startswith("xn--")):
        return None
    return ascii_host


def domain_display_forms(ascii_host: str) -> set[str]:
    """ASCII and Unicode spellings of a host, for matching against the original text."""
    forms = {ascii_host}
    try:
        forms.add(idna.decode(ascii_host))
    except idna.IDNAError:
        pass
    return forms


def _is_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True
