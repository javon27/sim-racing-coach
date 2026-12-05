"""Anthropic API key storage in the OS keyring (Windows Credential Manager,
per-user DPAPI). Entry stays in the app's own UI; keyring is silent storage.
The ANTHROPIC_API_KEY env var overrides the stored key for developers."""
from __future__ import annotations

import logging
import os
import re

import keyring
import keyring.errors

SERVICE = "SimCoach"
_USERS = {"anthropic": "anthropic_api_key", "openai": "openai_api_key"}
_ENVS = {"anthropic": "ANTHROPIC_API_KEY", "openai": "OPENAI_API_KEY"}
KEY_USER = _USERS["anthropic"]
_log = logging.getLogger(__name__)
# Printable ASCII only: a control char in a key reaches the HTTP header layer, whose
# error text echoes the whole header (key included) into the log chain.
_KEY_OK = re.compile(r"[!-~]{8,512}")


def valid_key(key) -> bool:
    return isinstance(key, str) and _KEY_OK.fullmatch(key) is not None


def _usable(key: str | None, where: str) -> str | None:
    key = key.strip() if isinstance(key, str) else None
    if not key:
        return None
    if not valid_key(key):
        _log.warning("ignoring malformed API key from %s", where)   # never the value
        return None
    return key


def get_api_key(provider: str = "anthropic") -> str | None:
    env = _usable(os.environ.get(_ENVS[provider]), "environment")
    if env:
        return env
    try:
        stored = keyring.get_password(SERVICE, _USERS[provider])
    except Exception:
        # No keyring backend (e.g. headless CI) -> behave as "no key set"
        return None
    return _usable(stored, "keyring")


def set_api_key(key: str, provider: str = "anthropic") -> None:
    key = key.strip() if isinstance(key, str) else ""
    if not key:
        raise ValueError("API key is empty")
    if not valid_key(key):
        raise ValueError("API key is malformed")
    keyring.set_password(SERVICE, _USERS[provider], key)


def has_api_key(provider: str = "anthropic") -> bool:
    return get_api_key(provider) is not None


def clear_api_key(provider: str = "anthropic") -> None:
    try:
        keyring.delete_password(SERVICE, _USERS[provider])
    except Exception:
        pass
