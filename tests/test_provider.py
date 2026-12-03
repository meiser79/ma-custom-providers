"""Tests of the providers, loaded by a real server."""

import pytest
from music_assistant_models.enums import ProviderTier

from music_assistant.mass import MusicAssistant
from tests import DOMAINS


@pytest.mark.parametrize("domain", DOMAINS)
async def test_provider_loads(mass: MusicAssistant, domain: str) -> None:
    """The server loads each provider of this repository as a community provider."""
    assert mass.get_provider_manifest(domain).tier == ProviderTier.COMMUNITY
