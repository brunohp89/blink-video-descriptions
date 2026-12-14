"""Builds describers from configuration."""

from __future__ import annotations

from blink_describer.config import (
    AnthropicConfig,
    AppConfig,
    GeminiConfig,
    OpenAICompatibleConfig,
)
from blink_describer.describers.base import BaseDescriber, DescriberError
from blink_describer.describers.chain import DescriberChain


class CloudNotAllowedError(DescriberError):
    """A cloud describer was requested but the paid tier was not confirmed."""


def build_describer(name: str, config: AppConfig) -> BaseDescriber:
    describer_config = config.describers[name]
    if isinstance(describer_config, OpenAICompatibleConfig):
        from blink_describer.describers.local_vision import LocalVisionDescriber

        return LocalVisionDescriber(name, describer_config)
    if isinstance(describer_config, AnthropicConfig):
        from blink_describer.describers.anthropic_vision import AnthropicDescriber

        return AnthropicDescriber(name, describer_config)
    if isinstance(describer_config, GeminiConfig):
        if not config.cloud.paid_tier_confirmed:
            raise CloudNotAllowedError(
                f"{name} is a cloud describer: set cloud.paid_tier_confirmed: true only after "
                "checking that the API key belongs to a billing-enabled project (the free tier "
                "may use inputs to improve Google products)."
            )
        from blink_describer.describers.gemini import GeminiDescriber

        return GeminiDescriber(name, describer_config, strip_audio_track=config.media.strip_audio)
    raise DescriberError(f"unsupported describer kind for {name}")  # pragma: no cover


def build_chain(config: AppConfig) -> DescriberChain:
    """The production describer chain from ``pipeline.chain``."""
    if config.pipeline is None:
        raise DescriberError("no pipeline.chain in the configuration")
    describers = [build_describer(name, config) for name in config.pipeline.chain]
    presence = config.presence
    active = presence if presence is not None and presence.mode == "active" else None
    return DescriberChain(
        describers,
        escalate_when=config.pipeline.escalate_when,
        policy=config.notifications,
        stop_when_home=active is not None and active.skip_escalation_when_home,
        notify_indoor_when_away=active is not None and active.notify_indoor_when_away,
        escalate_species=config.pipeline.escalate_species,
    )
