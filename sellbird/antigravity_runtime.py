"""How Sellbird starts the Antigravity CLI (`agy`) in headless print mode.

Each call runs ``agy --print`` from a fresh, empty temporary directory with
``--sandbox`` enabled (when supported) and the prompt passed on stdin rather
than argv, so prospect data is kept out of process listings and out of the
checkout's workspace files.

Because ``agy`` flags evolve across releases, ``check_cli()`` probes
``agy --help`` once per binary fingerprint to verify ``--print`` is available
and to detect optional flags (``--sandbox``, ``--print-timeout``,
``--output-format``, ``--disable-slash-commands``) before sending any prompt.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import threading
from contextlib import contextmanager
from pathlib import Path

REQUIRED_FLAGS = ("--print",)
OPTIONAL_FLAGS = (
    "--sandbox",
    "--print-timeout",
    "--output-format",
    "--disable-slash-commands",
)

HELP_TIMEOUT_SECONDS = 30

# Prompt stub passed to `--print` while the actual prompt travels on stdin.
STDIN_INSTRUCTION = (
    "Follow the instructions provided on stdin. "
    "Output ONLY the requested response with no preamble or extra commentary."
)

_capable: dict[tuple, frozenset[str]] = {}
_capable_lock = threading.Lock()


class AntigravityRuntimeError(Exception):
    """The Antigravity CLI (`agy`) can't be used until the operator acts."""


def find_agy(env: dict | None = None) -> str | None:
    """Full path of the ``agy`` executable on PATH, or None."""
    path = (env if env is not None else os.environ).get("PATH")
    return shutil.which("agy", path=path)


def _fingerprint(executable: str) -> tuple:
    real = os.path.realpath(executable)
    try:
        st = os.stat(real)
        return (real, st.st_mtime_ns, st.st_size)
    except OSError:
        return (real, None, None)


def fingerprint(env: dict | None = None) -> tuple:
    """Changes when the installed CLI binary changes (used to re-check pauses)."""
    exe = find_agy(env)
    return _fingerprint(exe) if exe else ("", None, None)


@contextmanager
def isolated_cwd():
    """A fresh empty directory outside the checkout, removed afterwards."""
    with tempfile.TemporaryDirectory(
        prefix="sellbird-agy-", ignore_cleanup_errors=True
    ) as tmp:
        yield str(Path(tmp).resolve())


def runtime_env(cwd: str, base: dict | None = None) -> dict:
    """Child environment with PWD pointed at the isolated temp directory."""
    env = dict(os.environ if base is None else base)
    env["PWD"] = cwd
    env.pop("OLDPWD", None)
    return env


def _probe_help(executable: str) -> str:
    """Run ``agy --help`` without starting a session or model call."""
    with isolated_cwd() as cwd:
        out = subprocess.run(
            [executable, "--help"],
            cwd=cwd,
            env=runtime_env(cwd),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=HELP_TIMEOUT_SECONDS,
        )
    out.check_returncode()
    return (out.stdout or "") + (out.stderr or "")


def _has_flag(help_text: str, flag: str) -> bool:
    return bool(re.search(rf"(?<![\w-]){re.escape(flag)}(?![\w-])", help_text))


def missing_flags(help_text: str) -> list[str]:
    return [f for f in REQUIRED_FLAGS if not _has_flag(help_text, f)]


def supported_optional_flags(help_text: str) -> frozenset[str]:
    return frozenset(f for f in OPTIONAL_FLAGS if _has_flag(help_text, f))


def check_cli(env: dict | None = None) -> tuple[str, frozenset[str]]:
    """Return ``(executable, optional_flags)`` or raise AntigravityRuntimeError."""
    exe = find_agy(env)
    if not exe:
        raise AntigravityRuntimeError(
            "Antigravity CLI ('agy') not found on PATH. Install Antigravity CLI "
            "and sign in before using brain.provider: antigravity."
        )
    key = _fingerprint(exe)
    with _capable_lock:
        if key in _capable:
            return exe, _capable[key]
    try:
        help_text = _probe_help(exe)
    except (OSError, subprocess.SubprocessError) as e:
        raise AntigravityRuntimeError(
            f"Could not run '{exe} --help' to check the Antigravity CLI "
            f"({type(e).__name__})."
        ) from e
    missing = missing_flags(help_text)
    if missing:
        raise AntigravityRuntimeError(
            f"This Antigravity CLI ({exe}) lacks {', '.join(missing)}, which "
            "Sellbird needs for non-interactive headless calls. Update with "
            "'agy update' and restart Sellbird."
        )
    opts = supported_optional_flags(help_text)
    with _capable_lock:
        _capable[key] = opts
    return exe, opts


def build_command(
    executable: str,
    model: str = "",
    *,
    prompt: str = "",
    timeout: float = 300.0,
    optional_flags: frozenset[str] = frozenset(),
) -> list[str]:
    """Build argv for one headless ``agy --print`` call.

    ``agy --print`` takes the prompt as its argument value (it does not read
    instructions from stdin when a string is passed to ``--print``).
    """
    cmd = [executable, "--print", prompt or STDIN_INSTRUCTION]
    if "--sandbox" in optional_flags:
        cmd.append("--sandbox")
    if "--print-timeout" in optional_flags and timeout > 0:
        cmd += ["--print-timeout", f"{max(1, int(timeout))}s"]
    if "--output-format" in optional_flags:
        cmd += ["--output-format", "json"]
    if "--disable-slash-commands" in optional_flags:
        cmd.append("--disable-slash-commands")
    if model:
        cmd += ["--model", model]
    return cmd


class AntigravityQuotaClient:
    """Placeholder quota reader for Antigravity.

    The Antigravity CLI does not expose a machine-readable utilization API yet,
    so ``get_utilization`` returns None and Brain falls back to Sellbird's own
    daily call counter (``usage_log.antigravity_calls``).
    """

    async def get_utilization(self):
        return None


def clear_cache():
    with _capable_lock:
        _capable.clear()
