"""The one User-Agent sent by every outbound HTTP client.

It carries the release version, never the checkout's dynamic local
segment (``+git...``): records hash their policy, so a User-Agent that
moved per commit would move observation ids and the pinned goldens.
"""

from __future__ import annotations

from .package_version import release_version

USER_AGENT = (
    f"gleam/{release_version()} (evidence collector for Debian packages; "
    "https://github.com/tzbkk/gleam; mailto:tzbkk@outlook.com)"
)
