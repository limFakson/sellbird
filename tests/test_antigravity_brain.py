"""Antigravity brain provider: config, CLI probe, isolated stdin execution, usage tracking."""

import asyncio
import os
import tempfile

import pytest
import pytest_asyncio

import sellbird.antigravity_runtime as agy_rt
import sellbird.brain as brain_mod
from sellbird.brain import Brain
from sellbird.config import BrainConfig
from sellbird.state import StateManager


@pytest_asyncio.fixture
async def state():
    with tempfile.TemporaryDirectory() as tmpdir:
        sm = StateManager(os.path.join(tmpdir, "test.db"))
        await sm.init_db()
        yield sm


def test_antigravity_config_accepted():
    cfg = BrainConfig(provider=" Antigravity ", model="gemini-3-pro")
    assert cfg.provider == "antigravity"
    assert cfg.model == "gemini-3-pro"


def test_build_command_respects_detected_optional_flags():
    cmd_min = agy_rt.build_command("/usr/local/bin/agy")
    assert cmd_min[:2] == ["/usr/local/bin/agy", "--print"]
    assert "--sandbox" not in cmd_min
    assert "--output-format" not in cmd_min

    opts = frozenset({"--sandbox", "--print-timeout", "--output-format", "--disable-slash-commands"})
    cmd_full = agy_rt.build_command(
        "/usr/local/bin/agy", "gemini-2.5-pro", timeout=120, optional_flags=opts
    )
    assert "--sandbox" in cmd_full
    assert cmd_full[cmd_full.index("--print-timeout") + 1] == "120s"
    assert cmd_full[cmd_full.index("--output-format") + 1] == "json"
    assert "--disable-slash-commands" in cmd_full
    assert cmd_full[cmd_full.index("--model") + 1] == "gemini-2.5-pro"


class _FakeProcess:
    def __init__(self, stdout: bytes, stderr: bytes = b"", returncode: int = 0):
        self._stdout = stdout
        self._stderr = stderr
        self.returncode = returncode
        self.stdin_data = None

    async def communicate(self, data=None):
        self.stdin_data = data
        return self._stdout, self._stderr

    def kill(self):
        pass

    async def wait(self):
        return self.returncode


@pytest.mark.asyncio
async def test_antigravity_brain_think_and_json(state, monkeypatch):
    monkeypatch.setattr(
        agy_rt,
        "check_cli",
        lambda env=None: ("/usr/local/bin/agy", frozenset({"--sandbox", "--print-timeout"})),
    )
    captured = {}

    async def fake_exec(*cmd, **kwargs):
        captured["cmd"] = list(cmd)
        captured["kwargs"] = kwargs
        proc = _FakeProcess(b'{"intent": "interested"}')
        captured["proc"] = proc
        return proc

    monkeypatch.setattr(brain_mod.asyncio, "create_subprocess_exec", fake_exec)

    brain = Brain(state, BrainConfig(provider="antigravity"))
    assert brain.provider_label == "Antigravity"
    assert await brain.preflight() == ""

    result = await brain.think_json("classify this reply", agent="handler", task="classify_intent")
    assert result == {"intent": "interested"}
    assert captured["cmd"][0] == "/usr/local/bin/agy"
    assert "--print" in captured["cmd"]
    assert "--sandbox" in captured["cmd"]
    print_idx = captured["cmd"].index("--print")
    assert "classify this reply" in captured["cmd"][print_idx + 1]
    assert await state.get_usage_today("antigravity") == 1
    assert await state.get_usage_today("claude") == 0
    rows = await state.usage_by_provider(days=1)
    assert [r["provider"] for r in rows] == ["antigravity"]


@pytest.mark.asyncio
async def test_antigravity_unwraps_json_envelope_array(state, monkeypatch):
    monkeypatch.setattr(
        agy_rt,
        "check_cli",
        lambda env=None: ("/usr/local/bin/agy", frozenset({"--output-format", "--sandbox"})),
    )
    envelope = (
        b'{"conversation_id":"c-1","status":"SUCCESS",'
        b'"response":"[{\\"subject\\":\\"hi\\",\\"body\\":\\"hello\\",\\"delay_days\\":0}]\\n",'
        b'"duration_seconds":2.5,"num_turns":1,'
        b'"usage":{"input_tokens":100,"output_tokens":20,"cache_read_tokens":50}}'
    )

    async def fake_exec(*cmd, **kwargs):
        return _FakeProcess(envelope)

    monkeypatch.setattr(brain_mod.asyncio, "create_subprocess_exec", fake_exec)
    brain = Brain(state, BrainConfig(provider="antigravity"))
    result = await brain.think_json("write sequence", agent="writer", task="generate_sequence")
    assert result == [{"subject": "hi", "body": "hello", "delay_days": 0}]


@pytest.mark.asyncio
async def test_antigravity_preflight_records_pause_when_cli_missing(state, monkeypatch):
    agy_rt.clear_cache()
    monkeypatch.setattr(agy_rt, "find_agy", lambda env=None: None)
    brain = Brain(state, BrainConfig(provider="antigravity"))
    problem = await brain.preflight()
    assert "agy" in problem
    assert brain.paused_reason == problem
