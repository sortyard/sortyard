"""The CI provider's status read, a port of the lane (SY-DEC-022 precedent, SY-DEC-010: an
integration lives here, outside the counted packages).

`github_actions_outage` is `build(ci_outage=...)`: true when the Actions component of
githubstatus.com is not `operational`. A status page that does not answer says nothing about
Actions, so the answer is false.
"""

from __future__ import annotations

import json
import urllib.request
from typing import Any

STATUS = "https://www.githubstatus.com/api/v2/components.json"


def github_actions_outage(url: str = STATUS, timeout: float = 10.0) -> bool:
    request = urllib.request.Request(url, headers={"User-Agent": "sortyard"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as reply:
            parts: list[Any] = json.loads(reply.read())["components"]
    except (OSError, ValueError, KeyError, TypeError):
        return False
    return any(p.get("name") == "Actions" and p.get("status") != "operational" for p in parts)
