# Published image

[`.github/workflows/publish.yml`](../.github/workflows/publish.yml) builds the `Dockerfile` for
every commit on `main` (and on demand, on `main`) and pushes it to the GitHub Container Registry
as `ghcr.io/sortyard/sortyard:<full commit sha>`. It then builds the replica worker image
(`replica/worker/`) on that image, pulled by digest, and pushes it as
`ghcr.io/sortyard/sortyard-replica-worker:<full commit sha>`: the worker of the install smoke
test's scripted lane ([`docs/install.md`](install.md)). Last it builds the agent worker
(`worker/`) on the same image and pushes it as `ghcr.io/sortyard/sortyard:worker-<full commit
sha>`, a tag of the same public package, and pulls it back by digest with no credential. It pushes with the job's own
`GITHUB_TOKEN` (`packages: write`), so no registry credential is stored anywhere. The job names
the environment `publish`, whose deployment branches are limited to `main`, refuses any other
ref, and never runs for a pull request. After the push it pulls the image by digest with no
credential (both packages must be public: GHCR makes a new package private, so the first
publish fails there until an admin of the owner sets each package's visibility to public, and
the job is run again), smoke-tests it, and writes `image=ghcr.io/sortyard/sortyard@sha256:...`, the worker image by
digest and the commit to the job summary (and as job outputs).

A deployment names the image by that digest, never by a tag: set `image.repository` to
`ghcr.io/sortyard/sortyard` (the default) and `image.digest` to the `sha256:...` value, and
every Sortyard container (API, kernel and its init container, red-main observer) is rendered as
`repository@sha256:...`. A value that is not `sha256:` plus 64 lower-case hex characters fails
the render. With `image.digest` empty the chart names the image by tag, as before.
