from __future__ import annotations

from datetime import time
from pathlib import Path

import pytest

from blink_describer.config import (
    ConfigError,
    GeminiConfig,
    OpenAICompatibleConfig,
    load_config,
)
from blink_describer.describers.factory import CloudNotAllowedError, build_describer

ROOT = Path(__file__).resolve().parents[1]


def test_example_config_is_valid() -> None:
    config = load_config(ROOT / "config.example.yaml")
    assert config.camera_location("Deck") is not None
    assert isinstance(config.describers["gemini_hydrogen_video"], GeminiConfig)
    assert not config.cloud.paid_tier_confirmed
    assert config.notifications.indoor_people_from == time(18, 0)
    assert config.notifications.indoor_people_until == time(6, 0)
    local = config.describers["lmstudio_pc"]
    assert isinstance(local, OpenAICompatibleConfig)
    assert local.gpu_guard is not None
    assert local.temperature == 0.0


def test_gemini_temperature_not_sent_by_default() -> None:
    config = load_config(ROOT / "config.example.yaml")
    gemini = config.describers["gemini_flash_lite_video"]
    assert isinstance(gemini, GeminiConfig)
    assert gemini.temperature is None


def test_unknown_backend_rejected(tmp_path: Path) -> None:
    text = (ROOT / "config.example.yaml").read_text()
    path = tmp_path / "config.yaml"
    path.write_text(text.replace("    - lmstudio_pc\n", "    - nope\n"))
    with pytest.raises(ConfigError, match="nope"):
        load_config(path)


def test_bad_timezone_rejected(tmp_path: Path) -> None:
    text = (ROOT / "config.example.yaml").read_text()
    path = tmp_path / "config.yaml"
    path.write_text(text.replace("America/New_York", "Mars/Olympus"))
    with pytest.raises(ConfigError, match="time zone"):
        load_config(path)


def test_cloud_blocked_until_paid_tier_confirmed() -> None:
    config = load_config(ROOT / "config.example.yaml")
    with pytest.raises(CloudNotAllowedError):
        build_describer("gemini_flash_lite_video", config)
