"""Tests of the providers in this repository."""

from pathlib import Path

REPOSITORY = Path(__file__).parents[1]
# each provider is in providers/<domain>, as the catalog takes it from a repository with several
PROVIDERS = REPOSITORY / "providers"
DOMAINS = sorted(path.name for path in PROVIDERS.iterdir() if (path / "manifest.json").is_file())
