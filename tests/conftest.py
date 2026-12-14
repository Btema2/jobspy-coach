"""Pytest configuration and shared fixtures."""
import pytest
from src.config import get_settings


@pytest.fixture(autouse=True)
def reset_settings_cache():
    """Ensure cached settings singleton does not leak across unit tests."""
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def pytest_collection_modifyitems(config, items):
    """Skip ``live`` tests (real network calls) unless the run was selected with ``-m live``."""
    if "live" in (config.getoption("markexpr") or ""):
        return
    skip_live = pytest.mark.skip(reason="live test: run explicitly with -m live")
    for item in items:
        if "live" in item.keywords:
            item.add_marker(skip_live)


@pytest.fixture(autouse=True)
def no_real_bot_poller(monkeypatch):
    """A DaemonService built from the real ``.env`` must never start a live Telegram poller in a test."""
    from src.scheduler.daemon import DaemonService

    monkeypatch.setattr(DaemonService, "_start_bot", lambda self: None, raising=False)


@pytest.fixture(autouse=True)
def no_real_summary_llm(monkeypatch):
    """The quiet-day report's AI summary must never reach a provider built from the real ``.env`` in a test.

    Tests of the summary give the daemon their own scripted ``ChatLLM`` (``daemon._summary_llm = lambda: llm``).
    """
    from src.scheduler.daemon import DaemonService

    monkeypatch.setattr(DaemonService, "_summary_llm", lambda self: None, raising=False)
