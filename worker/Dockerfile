# Sortyard's agent worker image (worker/README.md): the published Sortyard image, by digest,
# plus one layer with the toolchain, the Claude Code CLI (build, fix) and the Codex CLI (review),
# plus the agent command (agent.py, installed as `estate-agent`) and the sandbox of the commands
# Claude Code starts (sandbox.py, installed as `estate-sandbox`). No credential is in any layer:
# the model credentials reach the agent container at run time, as the lane secrets
# CLAUDE_CODE_OAUTH_TOKEN and CODEX_AUTH_JSON.
#
#   docker build --build-arg BASE=ghcr.io/sortyard/sortyard@sha256:... worker   (publish.yml)
ARG BASE
FROM ${BASE}

# Node 24: noncelogic/walwarden .nvmrc and engines (>=24 <25); walwarden-context builds on it too.
ARG NODE_VERSION=24.22.3
ARG NODE_SHA256=4f2b175a6d53a5c617a80dba2676238a0688cef28c6da4eba35c7d844e66fcfb

# pnpm (noncelogic/walwarden-context package.json packageManager), Claude Code and Codex (with
# its linux-x64 binary, an optional dependency locked with its own integrity hash): the exact
# versions of tools/package.json, each package checked against the integrity hash that
# tools/package-lock.json holds for it (`npm ci` refuses a package that does not match).
COPY tools/package.json tools/package-lock.json /opt/estate-tools/

USER root
# Node from nodejs.org, checked against the pinned sha256 before it is unpacked (the base image
# has Python and no curl); then the locked tools; then a passwd entry for the uid the image runs
# as, which Node and git expect to find.
RUN set -eu; \
    python3 -c 'import hashlib, io, sys, tarfile, urllib.request; \
v, want = sys.argv[1:3]; \
data = urllib.request.urlopen(f"https://nodejs.org/dist/v{v}/node-v{v}-linux-x64.tar.xz", timeout=300).read(); \
got = hashlib.sha256(data).hexdigest(); \
sys.exit(f"node sha256 {got} is not the pinned {want}") if got != want else None; \
t = tarfile.open(fileobj=io.BytesIO(data)); \
keep = [m for m in t if m.name.split("/", 1)[-1].split("/")[0] in ("bin", "lib", "include", "share")]; \
[setattr(m, "name", m.name.split("/", 1)[1]) for m in keep]; \
t.extractall("/usr/local", members=keep, filter="tar")' "$NODE_VERSION" "$NODE_SHA256"; \
    node --version; \
    cd /opt/estate-tools; \
    npm ci --omit=dev --no-audit --no-fund; \
    npm cache clean --force; \
    install -d -m 0755 /etc/codex; rm -rf /root/.npm /root/.cache /tmp/*; \
    ln -s /opt/estate-tools/node_modules/.bin/claude /opt/estate-tools/node_modules/.bin/codex /opt/estate-tools/node_modules/.bin/pnpm /opt/estate-tools/node_modules/.bin/pnpx /usr/local/bin/; \
    want() { node -p "require(\"/opt/estate-tools/package.json\").dependencies[\"$1\"]"; }; \
    test "$(claude --version | cut -d' ' -f1)" = "$(want @anthropic-ai/claude-code)"; \
    test "$(codex --version | cut -d' ' -f2)" = "$(want @openai/codex)"; \
    test "$(pnpm --version)" = "$(want pnpm)"; \
    getent passwd 10001 >/dev/null || useradd --uid 10001 --user-group --no-create-home --home-dir /work/agent-home --shell /bin/sh worker

# CI's services for a fix round (dv-worker-ci-services; README.md, "CI's services"):
# sortyard/sortyard's CI job `test` runs beside a Postgres 16 service and with helm v3.16.3, and
# those tests skip without them. helm is the release's static binary, checked against the pinned
# sha256. Postgres 16 is PGDG's (Debian 13 has 17 only): the server and client packages at the
# pinned version, fetched through apt from PGDG's archive repository, trixie-pgdg-archive on
# apt-archive.postgresql.org, which keeps every version (the live trixie-pgdg keeps about three,
# so a pin there stops building), its Release signed by the PGDG key, the key checked against
# the pinned sha256; and unpacked, not installed: no package
# script runs, so no cluster is made, no server is started, and no `postgres` user, init
# script, snakeoil key or postgresql-common is added. The JIT plugin and its bitcode are left
# out (LLVM is 100 MB; estate-ci-services sets jit = off). The shared libraries the binaries
# need come from Debian, and every ELF file is checked to load (ldd: a failure or a library
# "not found" fails the build). The PGDG source and key are gone
# again when the layer ends. No server runs here: estate-ci-services starts one at run time.
ARG HELM_VERSION=3.16.3
ARG HELM_SHA256=f5355c79190951eed23c5432a3b920e071f4c00a64f75e077de0dd4cb7b294ea
ARG POSTGRES_VERSION=16.16-1.pgdg13+1
# The system libraries a headless Chromium needs (Playwright's `install-deps chromium` list for
# Debian 13), so a repository's browser tests run as the image's user: the repository's own
# `playwright install` downloads the browser binary, which needs no root; these libraries do.
# No browser is installed here. The packages come from Debian 13's archive, authenticated by APT;
# they are not version-pinned, so a rebuild takes the archive's current point release.
ARG CHROMIUM_LIBS="libasound2t64 libatk-bridge2.0-0t64 libatk1.0-0t64 libatspi2.0-0t64 libcairo2 libcups2t64 libdbus-1-3 libdrm2 libgbm1 libglib2.0-0t64 libnspr4 libnss3 libpango-1.0-0 libx11-6 libxcb1 libxcomposite1 libxdamage1 libxext6 libxfixes3 libxkbcommon0 libxrandr2 fonts-liberation"
ARG PGDG_ASC_SHA256=0144068502a1eddd2a0280ede10ef607d1ec592ce819940991203941564e8e76
RUN set -eu; \
    python3 -c 'import hashlib, io, sys, tarfile, urllib.request; \
v, want = sys.argv[1:3]; \
data = urllib.request.urlopen(f"https://get.helm.sh/helm-v{v}-linux-amd64.tar.gz", timeout=300).read(); \
got = hashlib.sha256(data).hexdigest(); \
sys.exit(f"helm sha256 {got} is not the pinned {want}") if got != want else None; \
m = tarfile.open(fileobj=io.BytesIO(data)).extractfile("linux-amd64/helm").read(); \
open("/usr/local/bin/helm", "wb").write(m)' "$HELM_VERSION" "$HELM_SHA256"; \
    chmod 0755 /usr/local/bin/helm; \
    test "$(helm version --template '{{.Version}}')" = "v$HELM_VERSION"; \
    python3 -c 'import hashlib, sys, urllib.request; \
want = sys.argv[1]; \
data = urllib.request.urlopen("https://www.postgresql.org/media/keys/ACCC4CF8.asc", timeout=60).read(); \
got = hashlib.sha256(data).hexdigest(); \
sys.exit(f"PGDG key sha256 {got} is not the pinned {want}") if got != want else None; \
open("/usr/share/keyrings/estate-pgdg.asc", "wb").write(data)' "$PGDG_ASC_SHA256"; \
    echo "deb [signed-by=/usr/share/keyrings/estate-pgdg.asc] https://apt-archive.postgresql.org/pub/repos/apt trixie-pgdg-archive main" > /etc/apt/sources.list.d/estate-pgdg.list; \
    printf 'Package: *\nPin: origin apt-archive.postgresql.org\nPin-Priority: 1\n' > /etc/apt/preferences.d/estate-pgdg; \
    apt-get update -qq; \
    mkdir /tmp/pg; cd /tmp/pg; \
    apt-get download -qq "postgresql-16=$POSTGRES_VERSION" "postgresql-client-16=$POSTGRES_VERSION"; \
    for deb in ./*.deb; do dpkg-deb -x "$deb" unpacked; done; \
    rm -rf unpacked/usr/lib/postgresql/16/lib/bitcode unpacked/usr/lib/postgresql/16/lib/llvmjit*; \
    install -d /usr/lib/postgresql /usr/share/postgresql; \
    cp -a unpacked/usr/lib/postgresql/16 /usr/lib/postgresql/16; \
    cp -a unpacked/usr/share/postgresql/16 /usr/share/postgresql/16; \
    cd /; rm -rf /tmp/pg /etc/apt/sources.list.d/estate-pgdg.list /etc/apt/preferences.d/estate-pgdg /usr/share/keyrings/estate-pgdg.asc; \
    apt-get install -y -qq --no-install-recommends libpq5 libicu76 libxml2 libxslt1.1; \
    apt-get install -y -qq --no-install-recommends $CHROMIUM_LIBS; \
    rm -rf /var/lib/apt/lists/* /var/cache/apt/archives/*.deb; \
    python3 -c 'import os, subprocess, sys; \
files = [os.path.join(d, n) for d, _, names in os.walk(sys.argv[1]) for n in names]; \
elf = [f for f in files if os.path.isfile(f) and not os.path.islink(f) and open(f, "rb").read(4) == b"\x7fELF"]; \
runs = [(f, subprocess.run(["ldd", f], capture_output=True, text=True)) for f in elf]; \
bad = [f"{f}: exit {r.returncode} {r.stdout.strip()} {r.stderr.strip()}" for f, r in runs if r.returncode != 0 or "not found" in r.stdout]; \
sys.exit("\n".join(["the Postgres binaries cannot load:", *bad] if bad else ["no ELF file under " + sys.argv[1]])) if bad or not elf else print(f"{len(elf)} ELF files load")' /usr/lib/postgresql/16; \
    for tool in psql pg_isready pg_dump pg_restore createdb dropdb; do ln -s "/usr/lib/postgresql/16/bin/$tool" /usr/local/bin/; done; \
    /usr/lib/postgresql/16/bin/postgres --version | grep -qF "PostgreSQL) ${POSTGRES_VERSION%%-*} "; \
    psql --version | grep -qF "PostgreSQL) ${POSTGRES_VERSION%%-*}"; \
    if getent passwd postgres; then echo "a postgres user was added" >&2; exit 1; fi; \
    test ! -e /etc/postgresql; test ! -e /var/lib/postgresql
COPY --chmod=0755 ci_services.py /usr/local/bin/estate-ci-services
COPY --chmod=0755 agent.py /usr/local/bin/estate-agent
# Every command Claude Code starts runs through estate-sandbox (CLAUDE_CODE_SHELL_PREFIX), in a
# Landlock domain the agent processes are outside of: it cannot ptrace, signal or write the
# memory of Claude Code, estate-agent or the entry point (SORTYARD-195; README.md, "Sandbox").
# It needs no privilege, no capability and no set-uid bit: the entry point sets no_new_privs.
COPY --chmod=0755 sandbox.py /usr/local/bin/estate-sandbox
# The commands Codex runs in a review (its own read-only sandbox) cannot read the login
# estate-agent writes for it: Codex's system requirements deny that path (README.md, "The
# review's sandbox"). estate-agent refuses to start Codex without this.
# /etc/codex is made 0755 in the toolchain layer above: `COPY --chmod` would give a directory it
# creates the file's mode, and uid 10001 cannot enter a 0644 /etc/codex (Codex then loads no
# requirements at all, and estate-agent refuses to start it).
COPY --chmod=0644 codex-requirements.toml /etc/codex/requirements.toml
USER 10001
# The uid that runs estate-agent and Codex reads the requirements, or the image is not built.
RUN test -r /etc/codex/requirements.toml && grep -q deny_read /etc/codex/requirements.toml
