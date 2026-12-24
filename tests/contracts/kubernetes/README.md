# Kubernetes contract fragment

`openapi.json` is a fragment of the Kubernetes OpenAPI (Swagger 2.0) document, cut by
`extract.py` in this directory. The jobs port (`src/sortyard/lane/jobs.py`) and its fake
(`tests/fake_jobs.py`) are held to it by `tests/test_jobs_contract.py`.

- Source: <https://raw.githubusercontent.com/kubernetes/kubernetes/v1.31.4/api/openapi-spec/swagger.json>
- Version: Kubernetes v1.31.4 (the version the local replica is tested with).
- Contents: the twenty operations the port uses (create, read, list, patch (its `spec.suspend`)
  and delete a batch/v1 Job; create, read and delete a core/v1 ConfigMap; create, read, patch and delete a core/v1 Secret;
  create, read, list and delete a core/v1 PersistentVolumeClaim; read a storage.k8s.io/v1 StorageClass;
  list core/v1 Pods and patch one (its finalizers); read a core/v1 Pod's log, `readCoreV1NamespacedPodLog`) with their
  parameters and the media types they consume and produce, and every definition those
  operations reach.
- Changes: `description` texts are dropped. Nothing else is edited.

To refresh it, download the document for the new version, set `VERSION` in `extract.py`, and
run `python tests/contracts/kubernetes/extract.py path/to/swagger.json`.

A pod's log is answered as `text/plain` (a `string`, the first media type the operation
produces). The document lists no `sinceTime` parameter for it, so the port reads a log from a
time on with `sinceSeconds` alone.

Three things the port relies on are not in that document, so the fake states them itself:

- Error answers (404, 409, 403, 422) are a `meta/v1 Status`. The document lists only the
  success responses of each operation; the Status shape is in the fragment and errors are held
  to it. Reference:
  <https://kubernetes.io/docs/reference/generated/kubernetes-api/v1.31/#status-v1-meta>
- A read with `Accept: application/json;as=PartialObjectMetadata;g=meta.k8s.io;v=v1` answers
  the object's metadata only (`apiVersion`, `kind: PartialObjectMetadata`, `metadata`). The
  port reads Secrets this way so that it never receives their data. The type is
  `PartialObjectMetadata` in
  <https://github.com/kubernetes/apimachinery/blob/v0.31.4/pkg/apis/meta/v1/types.go>; its
  schema here is composed from the fragment's `ObjectMeta`.
- A log read must ask for `Accept: */*` (or a JSON type): the API server refuses
  `Accept: text/plain` with 406 Not Acceptable, though the operation lists `text/plain` first
  among what it produces, and answers `*/*` with the plain text. Observed on pegasus-k3s-01
  (Kubernetes v1.31, k3s) on 2026-12-08 against a running pod: `text/plain` 406, `*/*` 200,
  `application/json` 200; the job-log collector's every read had failed with 406.
- A log read with `timestamps=true` leads each line with the RFC 3339 time (to the nanosecond)
  it was printed and a space; `limitBytes` answers the first that many bytes; a container that
  has not started yet answers 400 (a `Status`). Reference:
  <https://kubernetes.io/docs/reference/generated/kubernetes-api/v1.31/#read-log-pod-v1-core>

The fake holds bodies more strictly than the published schemas do: a field a schema does not
name is refused, so a misspelt field in a manifest fails a test.

`test-ca.crt` is a self-signed certificate made for the test of the in-cluster client
(`openssl req -x509 -newkey rsa:2048 -nodes -keyout /dev/null -days 36500`). Its key was never
kept; it secures nothing.
