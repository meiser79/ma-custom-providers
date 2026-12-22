"""
Enable the server's test fixture.

`mass` gives a started server in dev mode with this repository as its local provider folder.
"""

from music_assistant import providers
from tests import PROVIDERS

pytest_plugins = ["music_assistant.testing"]

# the tests import the providers as the server does, as music_assistant.providers.<domain>
if str(PROVIDERS) not in providers.__path__:
    providers.__path__.append(str(PROVIDERS))
