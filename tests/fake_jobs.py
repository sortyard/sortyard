"""A fake Kubernetes API server for the jobs port, held to the published OpenAPI.

`FakeCluster` serves, over real HTTP in this process, the operations the jobs port uses, and
nothing else. It is strict in both directions, against `tests/contracts/kubernetes/openapi.json`
(a fragment of the Kubernetes OpenAPI document; see the README there):

- a request must be a vendored operation, carry only that operation's query parameters, and
  have a body that matches the operation's body schema with no unknown field;
- every response is checked against the operation's response schema before it is sent.

Anything else is answered with an error and kept in `violations`, so a test can assert there
were none. Every exchange is kept in `exchanges` for the contract test to check again from
outside.

It also plays the cluster's part: a Job gets a pod, deleting an owner deletes what it owns, a
Secret's `stringData` is stored as `data`, and a pod cannot finish unless the ConfigMap and
Secrets it mounts exist. `finish`, `fail` and `vanish` are how a test ends a Job. `write` is a
container of a Job's pod printing: the kubelet keeps each line with the time it was printed, and
the pod's log is served as the API server serves it (`timestamps`, `sinceSeconds`, `limitBytes`;
a line not ended yet is served as far as it goes), until the pod is gone.
"""

from __future__ import annotations

import base64
import copy
import json
import pathlib
import re
import threading
import time
import urllib.parse
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from jsonschema import Draft4Validator  # type: ignore[import-untyped]

CONTRACT = pathlib.Path(__file__).parent / "contracts" / "kubernetes" / "openapi.json"
METADATA_ONLY = "application/json;as=PartialObjectMetadata;g=meta.k8s.io;v=v1"
STATUS = "io.k8s.apimachinery.pkg.apis.meta.v1.Status"
PARTIAL = "PartialObjectMetadata"
# What the API server lets an object hold: its annotations, all of them, and a Secret's or
# ConfigMap's data (keys and values, in bytes).
ANNOTATIONS, DATA = 262_144, 1_048_576
# What the API server answers a pod's log to (observed; the README says why it is not
# the operation's `produces`).
LOG_ACCEPTED = frozenset({"*/*", "application/json"})
_DNS_LABEL = re.compile(r"[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?")
_PREFIX = "#/definitions/"


class Contract:
    """The vendored fragment: which operations exist and what each kind looks like."""

    def __init__(self) -> None:
        document = json.loads(CONTRACT.read_text())
        self.version: str = document["version"]
        self.paths: dict[str, Any] = document["paths"]
        definitions: dict[str, Any] = copy.deepcopy(document["definitions"])
        # Not in the OpenAPI document: the metadata-only form any resource can be read as
        # (meta/v1 PartialObjectMetadata; the README gives the source).
        meta = {"$ref": _PREFIX + "io.k8s.apimachinery.pkg.apis.meta.v1.ObjectMeta"}
        text = {"type": "string"}
        definitions[PARTIAL] = {
            "type": "object",
            "required": ["apiVersion", "kind", "metadata"],
            "properties": {"apiVersion": text, "kind": {"enum": [PARTIAL]}, "metadata": meta},
        }
        # The published schemas let unknown fields through; the API server does not keep
        # them. Held strictly here, a misspelt field is refused.
        for definition in definitions.values():
            if "properties" in definition:
                definition.setdefault("additionalProperties", False)
        self.definitions = definitions

    def operation(self, method: str, path: str) -> tuple[dict[str, Any], dict[str, str]] | None:
        """The vendored operation a request names, with its path parameters."""
        for template, methods in self.paths.items():
            pattern = re.sub(r"\{(\w+)\}", r"(?P<\1>[^/]+)", template)
            match = re.fullmatch(pattern, path)
            if match and method.lower() in methods:
                return methods[method.lower()], match.groupdict()
        return None

    def errors(self, definition: str | Mapping[str, Any], body: Any) -> list[str]:
        """How `body` breaks the schema of `definition` (a name or a `$ref`, or a schema given
        in place, as a log's `{"type": "string"}`)."""
        if isinstance(definition, Mapping):
            name, schema = "inline", {**definition, "definitions": self.definitions}
        else:
            name = definition.removeprefix(_PREFIX)
            schema = {"$ref": _PREFIX + name, "definitions": self.definitions}
        return sorted(
            f"{name} {'/'.join(str(part) for part in error.absolute_path)}: {error.message}"
            for error in Draft4Validator(schema).iter_errors(body)
        )


@dataclass(frozen=True)
class Exchange:
    """One request and its answer. `schema` is the definition the response was held to."""

    method: str
    path: str
    query: dict[str, str]
    operation: str
    request: Any
    status: int
    schema: str
    response: Any


@dataclass
class FakeCluster:
    namespace: str = "lanes"
    # The namespace credential values are kept in (R3, src/sortyard/secrets/kubernetes.py),
    # served beside the worker namespace; its objects are `credential_values`.
    credentials_namespace: str = "sortyard-credentials"
    credential_values: dict[tuple[str, str], dict[str, Any]] = field(default_factory=dict)
    token: str = "cluster-token"
    contract: Contract = field(default_factory=Contract)
    objects: dict[tuple[str, str], dict[str, Any]] = field(default_factory=dict)
    exchanges: list[Exchange] = field(default_factory=list)
    violations: list[str] = field(default_factory=list)
    # Reads of a Secret that asked for more than its metadata.
    secret_data_reads: int = 0
    # Answers to a Secret patch that carried its data (the patch did not ask for metadata only).
    secret_data_answers: int = 0
    # Of those reads, the ones of a Secret that is not a Job's own per-job secret (a lane's
    # secret, a stored credential): the launcher reads a per-job secret's tokens to revoke them.
    foreign_secret_reads: int = 0
    # Reads of a lane's own Secret (not the product's: no `sortyard-` name, not the `models`
    # Secret), by name: the launcher's R1 check reads the value of an entry no reference rule
    # left off (a deploy token, trace settings) to see that it holds no model credential.
    lane_secret_reads: list[str] = field(default_factory=list)
    # Reads of a credential value in the credentials namespace (the launcher's copy, R3).
    credential_value_reads: int = 0
    # Scripted refusals: (method, resource) -> HTTP status, answered instead of acting.
    refuse: dict[tuple[str, str], int] = field(default_factory=dict)
    # Scripted refusals of one object, once: (method, resource, name) -> HTTP status, answered
    # instead of acting the first time; the next request acts (a create's name is its body's).
    refuse_once: dict[tuple[str, str, str], int] = field(default_factory=dict)
    # Scripted refusals of one object, every time: (method, resource, name) -> HTTP status.
    refuse_named: dict[tuple[str, str, str], int] = field(default_factory=dict)
    # What each container of each pod printed, as the kubelet keeps it: (pod, container) ->
    # [(when, text)], a text ending in a newline unless it is a line not ended yet (the last).
    printed: dict[tuple[str, str], list[tuple[float, str]]] = field(default_factory=dict)
    # (pod, container) whose log the kubelet cannot give (rotated away, its node gone): 400.
    unreadable: set[tuple[str, str]] = field(default_factory=set)
    # Scripted interleavings, once: (method, path suffix) -> a callable run when the first such
    # request arrives, before the cluster acts on it (another client's requests in between: a
    # concurrent sweep).
    before: dict[tuple[str, str], Callable[[], None]] = field(default_factory=dict)
    # Requests held in flight, once: (method, resource, name) whose first request is answered
    # 504 (the client's timeout) and not acted on yet; `land` acts on them later, as an API
    # server commits a request its client gave up on.
    defer: set[tuple[str, str, str]] = field(default_factory=set)
    in_flight: list[tuple[Any, ...]] = field(default_factory=list)
    url: str = ""

    def __post_init__(self) -> None:
        self._lock = threading.RLock()
        self._serial = 0
        self._server: ThreadingHTTPServer | None = None

    # -- serving -------------------------------------------------------------------------

    def __enter__(self) -> FakeCluster:
        cluster = self

        class Handler(BaseHTTPRequestHandler):
            def _serve(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                status, body = cluster.handle(self.command, self.path, dict(self.headers), raw)
                text = isinstance(body, str)  # a pod's log: plain text
                payload = body.encode() if text else json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "text/plain" if text else "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            do_GET = do_POST = do_DELETE = do_PUT = do_PATCH = _serve

            def log_message(self, format: str, *args: Any) -> None:
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}"
        # Polled often: `shutdown` waits for the next poll, 0.5 s by default, on every exit.
        self._thread = threading.Thread(
            target=self._server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
        )
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        assert self._server is not None
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=10)

    # -- the API -------------------------------------------------------------------------

    def _status(self, code: int, reason: str, message: str = "") -> tuple[int, dict[str, Any]]:
        success = code < 400
        return code, {
            "kind": "Status",
            "apiVersion": "v1",
            "metadata": {},
            "status": "Success" if success else "Failure",
            "message": message,
            "reason": reason,
            "code": code,
        }

    def handle(
        self, method: str, target: str, headers: dict[str, str], raw: bytes
    ) -> tuple[int, Any]:
        with self._lock:
            path = urllib.parse.urlsplit(target).path
            hooks = [k for k in self.before if k[0] == method and path.endswith(k[1])]
            hook = self.before.pop(hooks[0]) if hooks else None
        if hook is not None:  # outside the lock: the other client's requests are served
            hook()
        with self._lock:
            headers = {name.title(): value for name, value in headers.items()}
            split = urllib.parse.urlsplit(target)
            query = dict(urllib.parse.parse_qsl(split.query, keep_blank_values=True))
            try:
                request = json.loads(raw) if raw else None
            except ValueError:
                request = raw.decode(errors="replace")
            found = self.contract.operation(method, split.path)
            schema: str = STATUS
            inline: Mapping[str, Any] | None = None
            if headers.get("Authorization") != f"Bearer {self.token}":
                status, body = self._status(401, "Unauthorized", "Unauthorized")
            elif found is None:
                self.violations.append(f"{method} {split.path} is not a vendored operation")
                status, body = self._status(404, "NotFound", "no such operation")
            else:
                operation, where = found
                status, body = self._operate(method, operation, where, query, headers, request)
                answer = operation["responses"][str(status)]["schema"] if status < 300 else {}
                if "$ref" in answer:
                    schema = answer["$ref"]
                    if body.get("kind") == PARTIAL:
                        schema = PARTIAL
                    schema = schema.removeprefix(_PREFIX)
                elif answer:  # a schema in place: a pod's log is a string
                    schema, inline = str(answer.get("type")), answer
            for error in self.contract.errors(schema if inline is None else inline, body):
                self.violations.append(f"response to {method} {split.path}: {error}")
            name = found[0]["operationId"] if found else ""
            self.exchanges.append(
                Exchange(method, split.path, query, name, request, status, schema, body)
            )
            return status, body

    def _operate(
        self,
        method: str,
        operation: dict[str, Any],
        where: dict[str, str],
        query: dict[str, str],
        headers: dict[str, str],
        request: Any,
    ) -> tuple[int, Any]:
        what = f"{method} {operation['operationId']}"
        parameters = operation["parameters"]
        allowed = {p["name"] for p in parameters if p["in"] == "query"}
        if set(query) - allowed:
            self.violations.append(f"{what}: undocumented query {sorted(set(query) - allowed)}")
            return self._status(400, "BadRequest", "unknown query parameter")
        body_schema = next((p["schema"]["$ref"] for p in parameters if p["in"] == "body"), None)
        if request is not None:
            consumes = operation.get("consumes") or ["*/*"]
            accepted = ["application/json"] if consumes == ["*/*"] else consumes
            if headers.get("Content-Type", "").split(";")[0].strip() not in accepted:
                self.violations.append(f"{what}: Content-Type {headers.get('Content-Type')!r}")
                return self._status(415, "UnsupportedMediaType", "unsupported media type")
        json_patch = headers.get("Content-Type", "").split(";")[0].strip() == JSON_PATCH
        if request is not None or method == "POST":
            errors = (
                # A JSON patch is a list of operations (RFC 6902), which the API server takes
                # though the document's Patch is typed an object.
                _json_patch_errors(request)
                if json_patch and body_schema
                else self.contract.errors(body_schema, request)
                if body_schema
                else ["a body was sent"]
            )
            if errors:
                self.violations.append(f"{what}: request body: {errors}")
                return self._status(422, "Invalid", "; ".join(errors))
        if where["namespace"] != self.namespace:
            if where["namespace"] != self.credentials_namespace:
                return self._status(404, "NotFound", "no such namespace")
            # The credentials namespace: the same API, on its own objects.
            held, self.objects = self.objects, self.credential_values
            space = self.namespace
            self.namespace = self.credentials_namespace
            try:
                return self._operate(method, operation, where, query, headers, request)
            finally:
                self.objects, self.namespace = held, space
        resource = operation["operationId"].rsplit("Namespaced", 1)[1].lower()  # job, secret...
        if (method, resource) in self.refuse:
            return self._status(self.refuse[(method, resource)], "Forbidden", "refused by script")
        name = where.get("name", "")
        body = request if isinstance(request, dict) else {}
        named = name or (body.get("metadata") or {}).get("name", "")
        if once := self.refuse_once.pop((method, resource, named), 0):
            return self._status(once, "ServiceUnavailable", "refused once by script")
        if (method, resource, named) in self.refuse_named:
            status = self.refuse_named[(method, resource, named)]
            return self._status(status, "Forbidden", "refused by script")
        if (method, resource, named) in self.defer:
            self.defer.discard((method, resource, named))
            pending = (method, operation, where, query, headers, copy.deepcopy(request))
            self.in_flight.append(pending)
            return self._status(504, "Timeout", "the request is still being processed")
        if resource == "podlog":
            # The API server answers the log to `*/*` (or a JSON type) and refuses
            # `text/plain` with 406, though the document says it produces it (README).
            if headers.get("Accept") not in LOG_ACCEPTED:
                self.violations.append(f"{what}: Accept {headers.get('Accept')!r}")
                return self._status(406, "NotAcceptable", "not a media type the log is in")
            return self._log(name, query)
        if method == "POST":
            status, made = self._create(resource, request)
            if status < 300 and headers.get("Accept") == METADATA_ONLY:
                return status, {
                    "kind": PARTIAL,
                    "apiVersion": "meta.k8s.io/v1",
                    "metadata": copy.deepcopy(made["metadata"]),
                }
            return status, made
        if operation["operationId"].startswith("list"):
            return 200, self._list(resource, query.get("labelSelector", ""))
        current = self.objects.get((resource, name))
        if current is None:
            return self._status(404, "NotFound", f'{resource}s "{name}" not found')
        if method in ("PATCH", "PUT") and resource == "secret" and current.get("immutable"):
            # An immutable Secret's data is never changed (the API server refuses it).
            self.violations.append(f"{what}: a write of immutable Secret {name}")
            return self._status(422, "Invalid", "field is immutable when `immutable` is set")
        if method == "DELETE":
            # A uid precondition, as the API server holds it: 409 Conflict on another object;
            # and a resourceVersion one: 409 Conflict on another version of the object.
            pre = (request or {}).get("preconditions") or {}
            for key in ("uid", "resourceVersion"):
                if pre.get(key) is not None and pre[key] != current["metadata"].get(key):
                    return self._status(
                        409, "Conflict", f'{resource}s "{name}": the precondition on {key} failed'
                    )
            orphan = (request or {}).get("propagationPolicy") == "Orphan"
            self._remove(resource, name, cascade=not orphan)
            return self._status(200, "", "")
        if method == "PATCH" and json_patch:
            # A JSON patch (RFC 6902) of a Secret's labels, annotations and data, as the API
            # server applies it: every operation or none; a failed `test` (or a removal of what
            # is not there) refuses the patch, 422.
            merged = copy.deepcopy(current)
            for op in request:
                part, _, key = op["path"].lstrip("/").rpartition("/")
                key = key.replace("~1", "/").replace("~0", "~")
                owner: dict[str, Any] = merged if part == "data" else merged["metadata"]
                field = "data" if part == "data" else part.removeprefix("metadata/")
                if part not in ("data", "metadata/labels", "metadata/annotations"):
                    self.violations.append(f"{what}: the patch is not one the fake applies")
                    return self._status(422, "Invalid", "patch refused")
                values: dict[str, Any] | None = owner.get(field)
                if op["op"] == "test":
                    if (values or {}).get(key) != op.get("value"):
                        return self._status(422, "Invalid", f"test failed at {op['path']}")
                elif op["op"] in ("add", "replace"):
                    if values is None or (op["op"] == "replace" and key not in values):
                        return self._status(422, "Invalid", f"no such path {op['path']}")
                    values[key] = op["value"]
                elif op["op"] == "remove":
                    if values is None or key not in values:
                        return self._status(422, "Invalid", f"no such path {op['path']}")
                    del values[key]
                else:
                    self.violations.append(f"{what}: the patch is not one the fake applies")
                    return self._status(422, "Invalid", "patch refused")
            if self.contract.errors("io.k8s.api.core.v1.Secret", merged):
                self.violations.append(f"{what}: the patch is not one the fake applies")
                return self._status(422, "Invalid", "patch refused")
            self._serial += 1
            merged["metadata"]["resourceVersion"] = str(self._serial)
            self.objects[(resource, name)] = merged
            if headers.get("Accept") == METADATA_ONLY:
                return 200, {
                    "kind": PARTIAL,
                    "apiVersion": "meta.k8s.io/v1",
                    "metadata": copy.deepcopy(merged["metadata"]),
                }
            self.secret_data_answers += 1
            return 200, copy.deepcopy(merged)
        if method == "PATCH" and resource == "pod":
            # A JSON merge patch of a Pod's finalizers only, as the version read: a pod marked
            # for deletion goes once none is left. Anything else in a patch is refused.
            meta = request.get("metadata") or {}
            if set(request) - {"metadata"} or set(meta) - {"finalizers", "resourceVersion"}:
                self.violations.append(f"{what}: the patch is not one the fake applies")
                return self._status(422, "Invalid", "patch refused")
            expected = meta.get("resourceVersion")
            if expected is not None and expected != current["metadata"].get("resourceVersion"):
                return self._status(409, "Conflict", f'pods "{name}": the object has been modified')
            if "finalizers" in meta:
                if meta["finalizers"]:
                    current["metadata"]["finalizers"] = list(meta["finalizers"])
                else:
                    current["metadata"].pop("finalizers", None)
            self._serial += 1
            current["metadata"]["resourceVersion"] = str(self._serial)
            if "deletionTimestamp" in current["metadata"] and not current["metadata"].get(
                "finalizers"
            ):
                self._remove("pod", name)
            return 200, copy.deepcopy(current)
        if method == "PATCH" and resource == "job" and "spec" not in request:
            # A JSON merge patch of a Job's annotations only, as the version read (its release
            # record, `RELEASED`): a null removes one. Anything else in it is refused.
            meta = request.get("metadata") or {}
            if (
                set(request) - {"metadata"}
                or set(meta) - {"annotations", "resourceVersion"}
                or not isinstance(meta.get("annotations"), dict)
            ):
                self.violations.append(f"{what}: the patch is not one the fake applies")
                return self._status(422, "Invalid", "patch refused")
            expected = meta.get("resourceVersion")
            if expected is not None and expected != current["metadata"].get("resourceVersion"):
                return self._status(409, "Conflict", f'jobs "{name}": the object has been modified')
            merged = _merge(current["metadata"].get("annotations"), meta["annotations"])
            if merged:
                current["metadata"]["annotations"] = merged
            else:
                current["metadata"].pop("annotations", None)
            self._serial += 1
            current["metadata"]["resourceVersion"] = str(self._serial)
            return 200, copy.deepcopy(current)
        if method == "PATCH" and resource == "job":
            # A JSON merge patch of a Job's `spec.suspend` (with its annotations, as a release
            # writes its record in the same patch), as the version read. Suspended, the Job
            # controller makes no pod and deletes its active ones (a pod held until collected
            # is only marked for deletion). As the API server does, a patch that changes
            # nothing leaves the version as it is.
            meta = request.get("metadata") or {}
            if (
                set(request) - {"metadata", "spec"}
                or set(meta) - {"resourceVersion", "annotations"}
                or not isinstance(meta.get("annotations", {}), dict)
                or set(request.get("spec") or {}) != {"suspend"}
            ):
                self.violations.append(f"{what}: the patch is not one the fake applies")
                return self._status(422, "Invalid", "patch refused")
            expected = meta.get("resourceVersion")
            if expected is not None and expected != current["metadata"].get("resourceVersion"):
                return self._status(409, "Conflict", f'jobs "{name}": the object has been modified')
            before = copy.deepcopy(current)
            if "annotations" in meta:
                merged = _merge(current["metadata"].get("annotations"), meta["annotations"])
                if merged:
                    current["metadata"]["annotations"] = merged
                else:
                    current["metadata"].pop("annotations", None)
            current["spec"]["suspend"] = bool(request["spec"]["suspend"])
            if current == before:
                return 200, copy.deepcopy(current)
            self._serial += 1
            current["metadata"]["resourceVersion"] = str(self._serial)
            if current["spec"]["suspend"]:
                uid = current["metadata"]["uid"]
                for (kind, other), pod in list(self.objects.items()):
                    owners = pod["metadata"].get("ownerReferences") or ()
                    phase = (pod.get("status") or {}).get("phase")
                    if (
                        kind == "pod"
                        and any(o["uid"] == uid for o in owners)
                        and phase
                        not in (
                            "Succeeded",
                            "Failed",
                        )
                    ):
                        self._serial += 1
                        pod["metadata"]["resourceVersion"] = str(self._serial)
                        self._remove("pod", other)
            elif not self._pods_of(current):
                self._make_pod(current)  # let go of its suspension: its controller makes one
            return 200, copy.deepcopy(current)
        if method == "PATCH" and resource == "configmap":
            # A JSON merge patch of a ConfigMap's owners (a brief written before its Job, given
            # to it): the list is replaced whole; a resourceVersion is a precondition.
            meta = request.get("metadata") or {}
            expected = meta.get("resourceVersion")
            if expected is not None and expected != current["metadata"].get("resourceVersion"):
                return self._status(
                    409, "Conflict", f'{resource}s "{name}": the object has been modified'
                )
            merged = copy.deepcopy(current)
            if set(request) - {"metadata"} or set(meta) - {"ownerReferences", "resourceVersion"}:
                self.violations.append(f"{what}: the patch is not one the fake applies")
                return self._status(422, "Invalid", "patch refused")
            merged["metadata"]["ownerReferences"] = meta.get("ownerReferences") or []
            if self.contract.errors("io.k8s.api.core.v1.ConfigMap", merged):
                self.violations.append(f"{what}: the patch is not one the fake applies")
                return self._status(422, "Invalid", "patch refused")
            self._serial += 1
            merged["metadata"]["resourceVersion"] = str(self._serial)
            self.objects[(resource, name)] = merged
            return 200, copy.deepcopy(merged)
        if method == "PATCH":
            # A JSON merge patch (RFC 7386) of a Secret's labels, annotations and data: a null
            # removes a key. Anything else in a patch is refused.
            merged = copy.deepcopy(current)
            meta = request.get("metadata") or {}
            # A resourceVersion in a patch is a precondition, as the API server makes it: the
            # patch applies only to that version of the object, else 409 Conflict.
            expected = meta.get("resourceVersion")
            if expected is not None and expected != current["metadata"].get("resourceVersion"):
                return self._status(
                    409, "Conflict", f'{resource}s "{name}": the object has been modified'
                )
            for part in ("labels", "annotations"):
                if part in meta:
                    merged["metadata"][part] = _merge(merged["metadata"].get(part), meta[part])
            data = _merge(merged.get("data"), request.get("data") or {})
            for key, value in (request.get("stringData") or {}).items():
                data[key] = base64.b64encode(value.encode()).decode()
            merged["data"] = data
            for part in ("labels", "annotations"):
                if merged["metadata"].get(part) == {}:
                    del merged["metadata"][part]
            if (
                set(request) - {"metadata", "data", "stringData"}
                or set(meta) - {"labels", "annotations", "resourceVersion"}
                or self.contract.errors("io.k8s.api.core.v1.Secret", merged)
            ):
                self.violations.append(f"{what}: the patch is not one the fake applies")
                return self._status(422, "Invalid", "patch refused")
            self._serial += 1
            merged["metadata"]["resourceVersion"] = str(self._serial)
            self.objects[(resource, name)] = merged
            if headers.get("Accept") == METADATA_ONLY:
                return 200, {
                    "kind": PARTIAL,
                    "apiVersion": "meta.k8s.io/v1",
                    "metadata": copy.deepcopy(merged["metadata"]),
                }
            self.secret_data_answers += 1
            return 200, copy.deepcopy(merged)
        if resource == "secret":
            if headers.get("Accept") == METADATA_ONLY:
                return 200, {
                    "kind": PARTIAL,
                    "apiVersion": "meta.k8s.io/v1",
                    "metadata": copy.deepcopy(current["metadata"]),
                }
            if self.namespace == self.credentials_namespace:
                # A credential value read by the launcher to copy it into a Job's own Secret
                # (R3): the one value read the kernel makes, counted apart.
                self.credential_value_reads += 1
                return 200, copy.deepcopy(current)
            self.secret_data_reads += 1
            owners = current["metadata"].get("ownerReferences") or ()
            if any(o.get("kind") == "Job" and o.get("name") == name for o in owners):
                pass  # a Job's own per-job secret
            elif not name.startswith("sortyard-") and name != "models":
                self.lane_secret_reads.append(name)
            else:
                self.foreign_secret_reads += 1  # a stored credential, the product's own
        return 200, copy.deepcopy(current)

    def _log(self, pod_name: str, query: dict[str, str]) -> tuple[int, Any]:
        """A pod's log as the API server answers it: one container's (the only one, when it is
        not named), each line led by its time with `timestamps=true`, from `sinceSeconds` ago,
        the first `limitBytes` bytes. A container that has not printed is one that has not
        started: 400, as for a container waiting to start."""
        pod = self.objects.get(("pod", pod_name))
        if pod is None:
            return self._status(404, "NotFound", f'pods "{pod_name}" not found')
        spec = pod["spec"]
        names = [made["name"] for made in [*spec.get("initContainers", ()), *spec["containers"]]]
        container = query.get("container") or (names[0] if len(names) == 1 else "")
        if container not in names:
            return self._status(400, "BadRequest", f"container {container!r} is not valid")
        if (pod_name, container) not in self.printed and not self._began(pod, container):
            return self._status(400, "BadRequest", f"container {container!r} is waiting to start")
        if (pod_name, container) in self.unreadable:  # the kubelet could not give it
            return self._status(400, "BadRequest", f"container {container!r}: log not readable")
        since = query.get("sinceSeconds")
        if since is not None and not since.isdigit():
            return self._status(400, "BadRequest", "sinceSeconds: not a whole number")
        start = time.time() - int(since) if since is not None else None
        text = "".join(
            (f"{rfc3339(at)} " if query.get("timestamps") == "true" else "") + line
            for at, line in self.printed.get((pod_name, container), ())
            if start is None or at >= start
        )
        limit = query.get("limitBytes")
        if limit is not None:
            text = text.encode()[: int(limit)].decode(errors="ignore")
        return 200, text

    @staticmethod
    def _began(pod: Mapping[str, Any], container: str) -> bool:
        """Whether the pod's status says the container started (running or terminated): its
        log is there, empty when it printed nothing, as the kubelet answers it."""
        status = pod.get("status") or {}
        for made in [
            *(status.get("initContainerStatuses") or ()),
            *(status.get("containerStatuses") or ()),
        ]:
            state = made.get("state") or {}
            if made.get("name") == container and ("running" in state or "terminated" in state):
                return True
        return False

    def _create(self, resource: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        name = (body.get("metadata") or {}).get("name", "")
        if not _DNS_LABEL.fullmatch(name):
            self.violations.append(f"{resource} name {name!r} is not a DNS label")
            return self._status(422, "Invalid", "metadata.name: not a DNS label")
        if (resource, name) in self.objects:
            return self._status(409, "AlreadyExists", f'{resource}s "{name}" already exists')
        # As the API server validates: an object's annotations, keys and values together, at
        # most 256 KiB; a Secret's or ConfigMap's data at most 1 MiB.
        noted = (body.get("metadata") or {}).get("annotations") or {}
        if sum(len(k.encode()) + len(str(v).encode()) for k, v in noted.items()) > ANNOTATIONS:
            return self._status(422, "Invalid", "metadata.annotations: Too long")
        payload = {**(body.get("data") or {}), **(body.get("stringData") or {})}
        if sum(len(k.encode()) + len(str(v).encode()) for k, v in payload.items()) > DATA:
            return self._status(422, "Invalid", "data: Too long")
        stored = copy.deepcopy(body)
        self._serial += 1
        stored["metadata"].update(
            namespace=self.namespace,
            uid=str(uuid.uuid4()),
            resourceVersion=str(self._serial),
            creationTimestamp="2026-01-01T00:00:00Z",
        )
        if resource == "secret":
            data = dict(stored.get("data") or {})
            for key, value in (stored.pop("stringData", None) or {}).items():
                data[key] = base64.b64encode(value.encode()).decode()
            stored["data"] = data
        self.objects[(resource, name)] = stored
        if resource == "job" and stored["spec"].get("suspend"):
            stored["status"] = {}  # suspended: its controller makes no pod
        elif resource == "job":
            self._make_pod(stored)
        return 201, copy.deepcopy(stored)

    def land(self) -> list[int]:
        """Act on every request held in flight (`defer`), in the order sent, as the API server
        commits them late: the status each was given."""
        landed, self.in_flight = self.in_flight, []
        with self._lock:
            return [self._operate(*held)[0] for held in landed]

    def _make_pod(self, stored: dict[str, Any]) -> None:
        """The Job controller makes the Job's pod (bound to no node yet, pending)."""
        name = stored["metadata"]["name"]
        stored["status"] = {**(stored.get("status") or {}), "active": 1}
        template = stored["spec"]["template"]
        self._serial += 1
        pod_name = f"{name}-{self._serial:05d}"
        self.objects[("pod", pod_name)] = {
            "kind": "Pod",
            "apiVersion": "v1",
            "metadata": {
                "name": pod_name,
                "namespace": self.namespace,
                "uid": str(uuid.uuid4()),
                "labels": dict((template.get("metadata") or {}).get("labels") or {}),
                "ownerReferences": [self._owner(stored)],
                "resourceVersion": str(self._serial),
                **(
                    {"finalizers": list(held)}
                    if (held := (template.get("metadata") or {}).get("finalizers"))
                    else {}
                ),
            },
            "spec": copy.deepcopy(template["spec"]),
            "status": {"phase": "Pending"},
        }

    def _pods_of(self, job: dict[str, Any]) -> list[dict[str, Any]]:
        uid = job["metadata"]["uid"]
        return [
            pod
            for (kind, _), pod in self.objects.items()
            if kind == "pod" and any(o["uid"] == uid for o in pod["metadata"]["ownerReferences"])
        ]

    def _owner(self, job: dict[str, Any]) -> dict[str, Any]:
        meta = job["metadata"]
        return {"apiVersion": "batch/v1", "kind": "Job", "name": meta["name"], "uid": meta["uid"]}

    def _list(self, resource: str, selector: str) -> dict[str, Any]:
        parts = [part for part in selector.split(",") if part]
        wanted = dict(part.split("=", 1) for part in parts if "=" in part)
        present = [part for part in parts if "=" not in part]  # `key`: the label exists
        if "!" in selector or any(not k or " " in k for k in present):
            self.violations.append(f"label selector {selector!r} is not key=value pairs")
        items = [
            copy.deepcopy(found)
            for (kind, _), found in sorted(self.objects.items())
            if kind == resource
            and all((found["metadata"].get("labels") or {}).get(k) == v for k, v in wanted.items())
            and all(k in (found["metadata"].get("labels") or {}) for k in present)
        ]
        kind = {"pod": "PodList", "job": "JobList"}[resource]
        version = "v1" if resource == "pod" else "batch/v1"
        return {"kind": kind, "apiVersion": version, "metadata": {}, "items": items}

    def _remove(self, resource: str, name: str, *, cascade: bool = True) -> None:
        held = self.objects.get((resource, name))
        if held is not None and held["metadata"].get("finalizers"):
            # As the API server does: an object with finalizers is only marked for deletion,
            # and goes once they are all taken off.
            held["metadata"].setdefault("deletionTimestamp", "2026-01-01T00:00:00Z")
            return
        gone = self.objects.pop((resource, name), None)
        if gone is None or not cascade:
            return
        for (kind, other), owned in list(self.objects.items()):
            owners = owned["metadata"].get("ownerReferences") or ()
            if any(owner["uid"] == gone["metadata"]["uid"] for owner in owners):
                self._remove(kind, other)

    # -- the test's hands ----------------------------------------------------------------

    def names(self, resource: str) -> list[str]:
        with self._lock:
            return sorted(name for kind, name in self.objects if kind == resource)

    def get(self, resource: str, name: str) -> dict[str, Any]:
        with self._lock:
            return copy.deepcopy(self.objects[(resource, name)])

    def secret_value(self, name: str, key: str) -> str:
        return base64.b64decode(self.get("secret", name)["data"][key]).decode()

    def add_secret(self, name: str, data: dict[str, str]) -> None:
        """A Secret that was in the namespace before any Job: one a lane declares."""
        with self._lock:
            encoded = {k: base64.b64encode(v.encode()).decode() for k, v in data.items()}
            self._serial += 1
            self.objects[("secret", name)] = {
                "kind": "Secret",
                "apiVersion": "v1",
                "metadata": {
                    "name": name,
                    "namespace": self.namespace,
                    "uid": str(uuid.uuid4()),
                    "resourceVersion": str(self._serial),
                },
                "type": "Opaque",
                "data": encoded,
            }

    def _pod_of(self, job: str) -> dict[str, Any]:
        uid = self.objects[("job", job)]["metadata"]["uid"]
        return next(
            pod
            for (kind, _), pod in self.objects.items()
            if kind == "pod" and pod["metadata"]["ownerReferences"][0]["uid"] == uid
        )

    def unstartable(self, job: str) -> list[str]:
        """Why the Job's pod could not start: what it mounts or reads that is not there."""
        with self._lock:
            try:
                spec = self._pod_of(job)["spec"]
            except StopIteration:  # suspended, not yet published: no pod made yet
                return ["no pod yet"]
            missing: list[str] = []
            for volume in spec.get("volumes") or ():
                if "configMap" in volume and ("configmap", volume["configMap"]["name"]) not in (
                    self.objects
                ):
                    missing.append(f"configmap {volume['configMap']['name']}")
                if "secret" in volume and ("secret", volume["secret"]["secretName"]) not in (
                    self.objects
                ):
                    missing.append(f"secret {volume['secret']['secretName']}")
                elif "secret" in volume:  # a projected key that is not there stops the pod too
                    held = self.objects[("secret", volume["secret"]["secretName"])]
                    for item in volume["secret"].get("items") or ():
                        if item["key"] not in (held.get("data") or {}):
                            missing.append(
                                f"secret {volume['secret']['secretName']} key {item['key']}"
                            )
            for container in [*spec.get("initContainers", ()), *spec["containers"]]:
                for variable in container.get("env") or ():
                    ref = (variable.get("valueFrom") or {}).get("secretKeyRef")
                    # An optional reference to what is not there starts without the variable.
                    if (
                        ref
                        and not ref.get("optional")
                        and ref["key"]
                        not in self.objects.get(("secret", ref["name"]), {}).get("data", {})
                    ):
                        missing.append(f"secret {ref['name']} key {ref['key']}")
            return missing

    def finish(
        self,
        job: str,
        message: str,
        exit_code: int = 0,
        container: str = "push",
        exits: Mapping[str, int] | None = None,
        messages: Mapping[str, str] | None = None,
        condition: bool = True,
        running: Sequence[str] = (),
    ) -> None:
        """The Job's pod ran: `container` ended with this exit status and termination message
        (but those named in `running`, which still run, and the Job reads as running), the
        others with the status `exits` gives them (success by default) and the message
        `messages` gives them (none by default). With `condition` false the pod's containers
        have ended but the Job controller has not yet set the Job's condition: it still reads
        as running.

        As the kubelet does, the message is cut at the container's share: 4096 bytes at most,
        and 12 KiB across the pod's containers, init containers included, shared equally. A
        pod that mounts something that does not exist never starts, so finishing it is a
        mistake of the test's subject.
        """
        with self._lock:
            pod = self._pod_of(job)
            started = bool((pod.get("status") or {}).get("containerStatuses"))
            # A pod that started already (its secret deleted since) goes on running.
            assert started or not self.unstartable(job), (
                f"the pod cannot start: {self.unstartable(job)}"
            )
            names = [made["name"] for made in pod["spec"]["containers"]]
            assert container in names, f"the pod has no container {container}: {names}"
            count = len(pod["spec"].get("initContainers", ())) + len(names)
            cut = message.encode()[: min(4096, 12288 // count)].decode(errors="ignore")
            others = dict(exits or {})
            said = {name: text for name, text in (messages or {}).items() if name != container}
            assert set(said) <= set(names), f"the pod has no container of {sorted(said)}"

            def ended(made: dict[str, Any]) -> dict[str, Any]:
                if made["name"] in running:
                    return {
                        "name": made["name"],
                        "image": made["image"],
                        "imageID": made["image"],
                        "ready": True,
                        "restartCount": 0,
                        "state": {"running": {"startedAt": "2026-01-01T00:00:00Z"}},
                    }
                code = exit_code if made["name"] == container else others.get(made["name"], 0)
                terminated = {"exitCode": code, "reason": "Completed" if code == 0 else "Error"}
                if made["name"] == container:
                    terminated["message"] = cut
                elif made["name"] in said:
                    share = min(4096, 12288 // count)
                    text = said[made["name"]].encode()[:share].decode(errors="ignore")
                    terminated["message"] = text
                return {
                    "name": made["name"],
                    "image": made["image"],
                    "imageID": made["image"],
                    "ready": False,
                    "restartCount": 0,
                    "state": {"terminated": terminated},
                }

            all_codes = [exit_code, *others.values()]
            pod["status"] = {
                "phase": "Succeeded" if not any(all_codes) else "Failed",
                "initContainerStatuses": [
                    ended(made) for made in pod["spec"].get("initContainers", ())
                ],
                "containerStatuses": [ended(made) for made in pod["spec"]["containers"]],
            }
            if running:
                pod["status"]["phase"] = "Running"
            if not condition or running:
                return
            done = {"type": "Complete", "status": "True"}
            failed = {"type": "Failed", "status": "True", "reason": "BackoffLimitExceeded"}
            self.objects[("job", job)]["status"] = (
                {"succeeded": 1, "conditions": [done]}
                if not any(all_codes)
                else {"failed": 1, "conditions": [failed]}
            )

    def write(self, job: str, container: str, text: str) -> None:
        """A container of the Job's pod prints `text` now: each line is kept with this time, and
        a last line with no newline is one not ended yet, which the next write goes on."""
        with self._lock:
            pod = self._pod_of(job)
            spec = pod["spec"]
            names = [
                made["name"] for made in [*spec.get("initContainers", ()), *spec["containers"]]
            ]
            assert container in names, f"the pod has no container {container}: {names}"
            kept = self.printed.setdefault((pod["metadata"]["name"], container), [])
            now = time.time()
            for part in text.splitlines(keepends=True):
                if kept and not kept[-1][1].endswith("\n"):
                    kept[-1] = (kept[-1][0], kept[-1][1] + part)  # the line goes on
                else:
                    kept.append((now, part))

    def fail(self, job: str, reason: str = "DeadlineExceeded", *, gone: bool = False) -> None:
        """The Job failed without its worker reporting (its deadline, say): the Job controller
        deletes its pod. A pod held until collected stays, marked for deletion, its containers
        ended (killed, those still running) and what each had written kept; any other is gone,
        and so is a held one with `gone` (let go since: its results were collected)."""
        with self._lock:
            uid = self.objects[("job", job)]["metadata"]["uid"]
            pod = self._pod_of(job)
            if pod["metadata"].get("finalizers") and not gone:
                status = pod.setdefault("status", {})
                for kind in ("initContainerStatuses", "containerStatuses"):
                    for made in status.get(kind) or ():
                        if (made.get("state") or {}).get("terminated") is None and made.get(
                            "state"
                        ):
                            made["state"] = {"terminated": {"exitCode": 137, "reason": "Error"}}
                bound = pod["spec"].get("nodeName") or status.get("containerStatuses")
                if bound:
                    # As the kubelet reports a pod it killed: every container of its spec has a
                    # terminated status, one that never started or reported too (exit 137).
                    for kind, key in (
                        ("initContainerStatuses", "initContainers"),
                        ("containerStatuses", "containers"),
                    ):
                        have = {made["name"] for made in status.get(kind) or ()}
                        status[kind] = [
                            *(status.get(kind) or ()),
                            *(
                                {
                                    "name": made["name"],
                                    "image": made["image"],
                                    "imageID": made["image"],
                                    "ready": False,
                                    "restartCount": 0,
                                    "state": {"terminated": {"exitCode": 137, "reason": "Error"}},
                                }
                                for made in pod["spec"].get(key) or ()
                                if made["name"] not in have
                            ),
                        ]
                status["phase"] = "Failed" if bound else status.get("phase", "Pending")
                self._remove("pod", pod["metadata"]["name"])
            else:
                self.objects.pop(("pod", pod["metadata"]["name"]))
            self.objects[("job", job)]["status"] = {
                "failed": 1,
                "conditions": [{"type": "Failed", "status": "True", "reason": reason}],
            }
            assert self.objects[("job", job)]["metadata"]["uid"] == uid

    def vanish(self, job: str) -> None:
        """The Job is gone with its pods (a node was lost, someone deleted it), but what it
        owned by reference is still there: the garbage collector has not come yet."""
        with self._lock:
            self.objects.pop(("pod", self._pod_of(job)["metadata"]["name"]))
            self.objects.pop(("job", job))


def rfc3339(at: float) -> str:
    """A time as the kubelet stamps a log line: RFC 3339 in UTC, to the nanosecond, with no
    trailing zeros in its fraction (Go's RFC3339Nano)."""
    whole = datetime.fromtimestamp(at, UTC)
    fraction = f"{whole.microsecond:06d}000".rstrip("0")
    return whole.strftime("%Y-%m-%dT%H:%M:%S") + (f".{fraction}" if fraction else "") + "Z"


JSON_PATCH = "application/json-patch+json"


def _json_patch_errors(request: Any) -> list[str]:
    """How ``request`` is not an RFC 6902 patch of the operations the fake applies."""
    if not isinstance(request, list) or not request:
        return ["a JSON patch is a non-empty list of operations"]
    errors = []
    for i, op in enumerate(request):
        if not isinstance(op, dict) or op.get("op") not in ("test", "add", "replace", "remove"):
            errors.append(f"operation {i}: not a test, add, replace or remove")
        elif not isinstance(op.get("path"), str) or not op["path"].startswith("/"):
            errors.append(f"operation {i}: no JSON pointer")
        elif op["op"] != "remove" and "value" not in op:
            errors.append(f"operation {i}: no value")
    return errors


def _merge(target: dict[str, Any] | None, patch: dict[str, Any]) -> dict[str, Any]:
    """One level of an RFC 7386 merge: a null value removes the key, any other sets it."""
    merged = dict(target or {})
    for key, value in patch.items():
        if value is None:
            merged.pop(key, None)
        else:
            merged[key] = value
    return merged


def add_credential_secrets(cluster: FakeCluster, annotations: dict[str, str] | None = None) -> None:
    """The four credential Secrets as the chart makes them: empty, Opaque, labelled."""
    from sortyard.secrets.kubernetes import LABEL
    from sortyard.secrets.slots import secret_names

    for name in secret_names():
        cluster.add_secret(name, {})
        made = cluster.objects[("secret", name)]["metadata"]
        made["labels"] = {LABEL: "true"}
        if annotations:
            made["annotations"] = dict(annotations)
    # The Claude sign-in's staging Secret, as the chart makes it with sign-in on: empty.
    from sortyard.secrets.kubernetes import STAGING

    cluster.add_secret(STAGING, {})


def collect_delete(jobs: Any, name: str) -> None:
    """Delete the Job `name` the one way the port has (`delete_collected`): letting go only the
    pods its results read now, as R4's rule does after collecting them. A Job that is gone
    already is not an error."""
    from sortyard.lane.jobs import SUCCEEDED, JobStatus

    jobs.delete_collected(name, jobs.results(name) or JobStatus(SUCCEEDED))


def collect_delete_earlier(jobs: Any, item: str, dispatch: int) -> None:
    """`collect_delete` of every Job of the item whose dispatch is below `dispatch`."""
    for name in jobs.earlier(item, dispatch):
        collect_delete(jobs, name)
