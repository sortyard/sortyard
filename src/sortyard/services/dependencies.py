"""The outage probe and the CI status read of the kernel (SY-DEC-017; SY-DEC-010: integrations
live here, outside the counted packages, as `sortyard.services.github_apps` does).

`Outside.answers(name)` is `sortyard.lane.retry.Dependencies` for the real world, one attempt
and no retry, as a wait's probe must be: `github` answers when the API replies at all (any
status below 500 but 429), `kubernetes` likewise on the cluster's address, and `github-actions`
when the Actions component of githubstatus.com is `operational` (a status page that does not
answer is not an outage of Actions: GitHub itself is then the `github` dependency's concern).
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import Any

from sortyard.lane.retry import ALERT_AFTER

ALERT_KIND = "drift"  # live state is not what the item needs (the spec's alert kinds)
RAISE = (
    "INSERT INTO sortyard.alert (doc) SELECT %s::jsonb WHERE NOT EXISTS (SELECT 1 FROM"
    " sortyard.alert WHERE (workspace_id, kind, doc -> 'subject' ->> 'ref') = (%s, %s, %s)"
    " AND state <> 'resolved')"
)
CLOSE = (
    "UPDATE sortyard.alert SET doc = doc || jsonb_build_object('state', 'resolved',"
    " 'resolved_at', %s::text) WHERE (workspace_id, kind, doc -> 'subject' ->> 'ref') ="
    " (%s, %s, %s) AND state <> 'resolved'"
)
STATUS = "https://www.githubstatus.com/api/v2/components.json"


class Outside:
    def __init__(
        self,
        urls: Mapping[str, str],
        *,
        status_url: str = STATUS,
        component: str = "Actions",
        timeout: float = 10.0,
        connect: Callable[[], Any] | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._connect, self._clock = connect, clock
        self._urls, self._status, self._component = dict(urls), status_url, component
        self._timeout = timeout

    def _get(self, url: str) -> tuple[int, bytes]:
        request = urllib.request.Request(url, headers={"User-Agent": "sortyard"})
        try:
            with urllib.request.urlopen(request, timeout=self._timeout) as reply:
                return int(reply.status), bytes(reply.read())
        except urllib.error.HTTPError as error:
            with error:
                return error.code, b""
        except (OSError, ValueError):
            return 0, b""

    def answers(self, name: str) -> bool:
        if name == "github-actions":
            status, body = self._get(self._status)
            try:
                parts = json.loads(body)["components"] if status == 200 else []
            except (ValueError, KeyError, TypeError):
                parts = []
            return all(
                p.get("status") == "operational" for p in parts if p.get("name") == self._component
            )
        url = self._urls.get(name)
        status = self._get(url)[0] if url else 200
        return status != 0 and status != 429 and status < 500

    def watch(self, tenant: str, name: str, since: str) -> bool:
        keys, now = [tenant, ALERT_KIND, name], datetime.fromtimestamp(self._clock(), UTC)
        up = self.answers(name)
        if self._connect is None:
            return up
        with self._connect() as conn:
            if up:
                conn.execute(CLOSE, [now.isoformat(), *keys])
            elif self._clock() - datetime.fromisoformat(since).timestamp() >= ALERT_AFTER:
                alert = {
                    "id": f"alert-dependency-{name}-{int(self._clock())}",
                    "workspace_id": tenant,
                    "kind": ALERT_KIND,
                    "summary": f"dependency-unavailable: {name}",
                    "subject": {"kind": "dependency", "ref": name},
                    "severity": "warning",
                    "state": "open",
                    "detected_at": since,
                }
                conn.execute(RAISE, [json.dumps(alert), *keys])
        return up
