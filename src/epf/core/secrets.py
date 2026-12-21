"""Credential resolver: env vars first, then configured command hooks, always redacted."""

from __future__ import annotations

import os
import subprocess
from collections.abc import Mapping


class SecretResolutionError(RuntimeError):
    """Raised when a configured secret hook fails (never contains secret material)."""


class SecretValue:
    """Wrapper whose str()/repr() always redact the underlying secret."""

    __slots__ = ("_value",)

    def __init__(self, value: str) -> None:
        self._value = value

    def reveal(self) -> str:
        """Return the raw secret value. Call only at the point of use."""
        return self._value

    def __repr__(self) -> str:
        return "SecretValue(***)"

    def __str__(self) -> str:
        return "***"

    def __bool__(self) -> bool:
        return bool(self._value)

    def __eq__(self, other: object) -> bool:
        if isinstance(other, SecretValue):
            return self._value == other._value
        return NotImplemented


def default_env_var_name(secret_name: str) -> str:
    """Convert a secret key name (e.g., ``digikey_client_id``) to ``EPF_DIGIKEY_CLIENT_ID``."""
    cleaned = secret_name.strip().upper().replace("-", "_").replace(".", "_")
    return cleaned if cleaned.startswith("EPF_") else f"EPF_{cleaned}"


def resolve_secret(
    name: str,
    *,
    env_var: str | None = None,
    command: str | None = None,
    environ: Mapping[str, str] | None = None,
    timeout_s: float = 10.0,
) -> SecretValue | None:
    """Resolve a credential from env var first, then optional command hook.

    Never reads plaintext ``.env`` files and never echoes raw secret output in errors.
    """
    env = os.environ if environ is None else environ
    target_env = env_var or default_env_var_name(name)
    raw_env = env.get(target_env)
    if raw_env is not None and raw_env.strip():
        return SecretValue(raw_env.strip())

    if not command:
        return None

    try:
        proc = subprocess.run(
            command,
            shell=True,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
            env=dict(env),
        )
    except subprocess.TimeoutExpired:
        raise SecretResolutionError(
            f"Secret command for '{name}' timed out after {timeout_s}s"
        ) from None
    except subprocess.SubprocessError:
        raise SecretResolutionError(f"Secret command for '{name}' failed") from None
    except OSError:
        raise SecretResolutionError(f"Secret command for '{name}' failed to execute") from None

    if proc.returncode != 0:
        raise SecretResolutionError(
            f"Secret command for '{name}' exited with status {proc.returncode}"
        )

    lines = proc.stdout.splitlines()
    if not lines or not lines[0].strip():
        raise SecretResolutionError(f"Secret command for '{name}' returned empty output")

    return SecretValue(lines[0].strip())
