"""Shared validation for model-generated links in local and mobile readers."""

from __future__ import annotations

import ipaddress
import re
from urllib.parse import urlsplit

MARKDOWN_LINK = re.compile(r"(?<!!)\[([^\]\n]+)\]\(((?:[^\s<>()]|\([^\s<>()]*\))+)\)")
_HOST_LABEL = re.compile(r"(?!-)[a-z0-9-]{1,63}(?<!-)\Z", re.IGNORECASE)
_LOCAL_SUFFIXES = {"local", "localhost", "internal", "lan", "home", "test", "invalid", "onion"}


def safe_https_url(value: str) -> str | None:
    """Accept public HTTPS destinations, without credentials or ambiguous authorities."""
    if not isinstance(value, str) or len(value) > 1500 or any(ord(char) < 33 or ord(char) == 127 for char in value):
        return None
    if "\\" in value:
        return None
    try:
        url = urlsplit(value)
        host = (url.hostname or "").rstrip(".")
        if url.scheme != "https" or not host or url.username is not None or url.password is not None:
            return None
        if url.port == 0:
            return None
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            labels = host.encode("idna").decode("ascii").casefold().split(".")
            if (len(labels) < 2 or labels[-1] in _LOCAL_SUFFIXES or not labels[-1][0:1].isalpha()
                    or not all(_HOST_LABEL.fullmatch(label) for label in labels)
                    or host.casefold().endswith(".home.arpa")):
                return None
        else:
            if not address.is_global or address.is_multicast:
                return None
    except (ValueError, UnicodeError):
        return None
    return value
