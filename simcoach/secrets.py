"""Anthropic API key storage in the OS keyring (Windows Credential Manager,
per-user DPAPI). Entry stays in the app's own UI; keyring is silent storage.
The ANTHROPIC_API_KEY env var overrides the stored key for developers."""
from __future__ import annotations

import os

import keyring
import keyring.errors

SERVICE = "SimCoach"
_USERS = {"anthropic": "anthropic_api_key", "openai": "openai_api_key"}
_ENVS = {"anthropic": "ANTHROPIC_API_KEY", "openai": "OPENAI_API_KEY"}
KEY_USER = _USERS["anthropic"]


def get_api_key(provider: str = "anthropic") -> str | None:
    env = os.environ.get(_ENVS[provider])
    if env and env.strip():
        return env.strip()
    try:
        stored = keyring.get_password(SERVICE, _USERS[provider])
    except Exception:
        # No keyring backend (e.g. headless CI) -> behave as "no key set"
        return None
    return stored.strip() if stored and stored.strip() else None


def set_api_key(key: str, provider: str = "anthropic") -> None:
    key = (key or "").strip()
    if not key:
        raise ValueError("API key is empty")
    keyring.set_password(SERVICE, _USERS[provider], key)


def has_api_key(provider: str = "anthropic") -> bool:
    return get_api_key(provider) is not None


def clear_api_key(provider: str = "anthropic") -> None:
    try:
        keyring.delete_password(SERVICE, _USERS[provider])
    except Exception:
        pass
