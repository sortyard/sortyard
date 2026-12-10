"""Read one API path as an operator, from inside the replica's API pod (replica/replica.sh).

    kubectl exec -i deployment/sortyard-api -- \\
        python - PATH ROLE_BINDING ON_BEHALF_OF < replica/read.py

Like replica/admit.py it gets an operator token for ROLE_BINDING from the interim credential
(`sortyard-api --issue-operator-token`'s function), naming the accountable human ON_BEHALF_OF
(SY-DEC-028 (4).3), and sends one request, here `GET PATH`, to the API's own port: the API, its
auth and its database answer as they answer any operator.
Prints the HTTP status and the reply (as JSON with sorted keys); exits 1 unless it is 200.
"""

from __future__ import annotations

import contextlib
import json
import sys
import urllib.error
import urllib.request

import psycopg

from sortyard.api import auth
from sortyard.services.api import Config


def operator_token(config: Config, role_binding: str, on_behalf_of: str) -> str:
    with psycopg.connect(config.conninfo(), autocommit=True) as conn:
        return auth.issue_operator_token(conn, role_binding, 600, on_behalf_of=on_behalf_of).token


def main(argv: list[str]) -> int:
    path, role_binding, on_behalf_of = argv[1:4]
    config = Config.from_env()
    request = urllib.request.Request(
        f"http://127.0.0.1:{config.port}{path}",
        headers={
            "Authorization": f"Bearer {operator_token(config, role_binding, on_behalf_of)}",
            "Accept": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            status, reply = response.status, response.read().decode()
    except urllib.error.HTTPError as error:
        with error:
            status, reply = error.code, error.read().decode()
    with contextlib.suppress(ValueError):  # a reply that is not JSON is printed as it came
        reply = json.dumps(json.loads(reply), sort_keys=True)
    print(status, reply)
    return 0 if status == 200 else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
