"""The browser extensions this app accepts, each with the browser of its store."""

import re

from app.core import packaged_extension_identity

# Edge Add-ons assigns the second identity. No other place names it.
STORE_EXTENSIONS = {
    "mldllkjpnnjhdccpofhebhlhigpefcba": "chrome",
    "jngpokbfppkgofjcdbaifmbielicomkn": "edge",
}


def trusted_extensions(configured: str | None = None) -> dict[str, str]:
    """Return every accepted identity, starting with the one older pairings used.

    A source checkout also accepts its configured build. A packaged app reads no setting.
    """
    if packaged_extension_identity.EXTENSION_ID is not None:
        return STORE_EXTENSIONS
    if configured is None:
        # First-run setup must not load the runtime settings with this module.
        from app.core.config import settings

        configured = settings.extension_id
    if not re.fullmatch(r"[a-p]{32}", configured):
        return STORE_EXTENSIONS
    return {configured: "chrome"} | STORE_EXTENSIONS


def paired_extension(recorded: str | None) -> str:
    """Return a pairing's identity. A pairing older than the record used the first one."""
    return recorded or next(iter(trusted_extensions()))
