"""Utility functions for rate-limit-guard.

Extracted from Hermes Agent's utils.py and simplified for standalone use.
"""

from __future__ import annotations

import errno
import os
import shutil
from pathlib import Path
from typing import Union
from urllib.parse import urlparse


def atomic_replace(tmp_path: Union[str, Path], target: Union[str, Path]) -> str:
    """Atomically move *tmp_path* onto *target*.

    Uses ``os.replace`` for the atomic swap.  Falls back to
    copy/fsync/unlink when the rename fails with ``EXDEV`` (cross-device)
    or ``EBUSY`` (bind-mount / busy file).

    Returns the resolved real path used for the replace.
    """
    target_str = str(target)
    real_path = (
        os.path.realpath(target_str)
        if os.path.islink(target_str)
        else target_str
    )
    tmp_str = str(tmp_path)
    try:
        os.replace(tmp_str, real_path)
    except OSError as exc:
        if exc.errno not in (errno.EXDEV, errno.EBUSY):
            raise
        shutil.copyfile(tmp_str, real_path)
        try:
            shutil.copystat(tmp_str, real_path)
        except OSError:
            pass
        try:
            with open(real_path, "rb") as f:
                os.fsync(f.fileno())
        except OSError:
            pass
        os.unlink(tmp_str)
    return real_path


def base_url_hostname(base_url: str) -> str:
    """Return the lowercased hostname for a base URL, or ``""`` if absent.

    Safe against substring false-positives — always parses the URL properly.
    """
    raw = (base_url or "").strip()
    if not raw:
        return ""
    parsed = urlparse(raw if "://" in raw else f"//{raw}")
    return (parsed.hostname or "").lower().rstrip(".")


def base_url_host_matches(base_url: str, domain: str) -> bool:
    """Return True when the base URL's hostname is *domain* or a subdomain.

    Safer counterpart to ``domain in base_url``, which is the substring
    false-positive class documented on ``base_url_hostname``.

        >>> base_url_host_matches("https://api.moonshot.ai/v1", "moonshot.ai")
        True
        >>> base_url_host_matches("https://evil.com/moonshot.ai/v1", "moonshot.ai")
        False
        >>> base_url_host_matches("https://moonshot.ai.evil/v1", "moonshot.ai")
        False
    """
    hostname = base_url_hostname(base_url)
    if not hostname:
        return False
    domain = (domain or "").strip().lower().rstrip(".")
    if not domain:
        return False
    return hostname == domain or hostname.endswith("." + domain)
