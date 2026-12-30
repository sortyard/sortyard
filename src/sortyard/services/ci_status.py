"""The CI provider's status read, a port of the lane (SY-DEC-022 precedent, SY-DEC-010: an
integration lives here, outside the counted packages).

`github_actions_outage` is `build(ci_outage=...)`: true when the Actions component of
githubstatus.com says that a part of it or all of it is out. `degraded_performance` is no
outage: checks still run and answer, and such a note can stand for hours over something that
this install does not use. A status page that does not answer says nothing about Actions, so
the answer is none (unknown), neither outage nor operational.
"""

from __future__ import annotations

import http.client
import json
import urllib.request
from typing import Any

OUT = ("partial_outage", "major_outage")
STATUS = "https://www.githubstatus.com/api/v2/components.json"


def github_actions_outage(url: str = STATUS, timeout: float = 10.0) -> bool | None:
    request = urllib.request.Request(url, headers={"User-Agent": "sortyard"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as reply:
            parts: list[Any] = json.loads(reply.read())["components"]
        status = [p.get("status") for p in parts if p.get("name") == "Actions"]
    except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError, AttributeError):
        return None  # no answer, or not the answer a status page gives
    return status[0] in OUT if status and isinstance(status[0], str) else None
