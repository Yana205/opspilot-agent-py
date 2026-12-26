"""Shared fixtures. Every test runs offline with the scripted model."""

from __future__ import annotations

import copy
import time
from collections.abc import Callable
from typing import Any

import pytest

from opspilot.config import Settings
from opspilot.llm.client import LLMClient
from opspilot.runner import Engine
from opspilot.sim.scenario import load_mock_script


def offline_settings(**overrides: Any) -> Settings:
    """Settings that ignore the local .env file, so a real API key is never picked up."""
    values: dict[str, Any] = {"llm_provider": "mock", "llm_backoff_seconds": 0.0}
    values.update(overrides)
    return Settings(_env_file=None, **values)


@pytest.fixture
def settings() -> Settings:
    return offline_settings()


@pytest.fixture
def engine(settings: Settings) -> Engine:
    return Engine(settings)


@pytest.fixture
def scripted_engine() -> Callable[..., Engine]:
    """Build an engine whose scripted model uses a modified script for one scenario."""

    def build(scenario_id: str, changes: dict[str, Any], **setting_overrides: Any) -> Engine:
        script = copy.deepcopy(load_mock_script(scenario_id))
        script.update(changes)
        settings = offline_settings(**setting_overrides)
        return Engine(settings, llm=LLMClient(settings, scripts={scenario_id: script}))

    return build


def wait_until(condition: Callable[[], bool], timeout: float = 5.0) -> None:
    """Poll until a condition holds (used for runs that execute in a worker thread)."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return
        time.sleep(0.01)
    raise AssertionError("condition was not met in time")
