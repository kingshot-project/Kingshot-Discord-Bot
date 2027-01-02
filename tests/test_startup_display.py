"""Startup messages on a terminal: each one gets its own line."""
import pytest

from cogs import bot_startup_display as startup


def shown(out):
    """What the terminal shows: text after a carriage return overwrites the line."""
    return [line.rsplit("\r", 1)[-1].rstrip() for line in out.rstrip("\n").split("\n")]


@pytest.fixture(autouse=True)
def terminal(monkeypatch):
    monkeypatch.setattr(startup, "_IS_TTY", True)
    monkeypatch.setattr(startup, "_last_phase_len", 0)


def test_result_replaces_the_progress_line(capsys):
    startup.phase_start("Checking")
    startup.phase_fail("Check failed", details=["offline"])
    assert shown(capsys.readouterr().out) == [f"  {startup._FAIL} Check failed", f"{startup._SUB}offline"]


def test_warning_starts_on_its_own_line(capsys):
    startup.phase_start("Downloading")
    startup.warn("Careful")
    startup.warn("Again")
    lines = shown(capsys.readouterr().out)
    assert len(lines) == 3 and "Downloading" in lines[0] and "Careful" in lines[1] and "Again" in lines[2]
