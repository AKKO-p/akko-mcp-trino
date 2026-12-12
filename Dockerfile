# The base image, pinned by the digest of its multi-platform index, the same in both stages;
# Dependabot moves the tag and the digest. Its Python is the one of the locks (requirements/*.txt):
# scripts/lock.sh reads it from here, and tests/test_locks.py checks that they agree.
FROM python:3.12.16-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016 AS build
WORKDIR /src
COPY pyproject.toml README.md LICENSE NOTICE ./
COPY akko_mcp_trino ./akko_mcp_trino
COPY providers/atlas ./providers/atlas
COPY requirements/build.txt requirements/kerberos.txt ./requirements/
# The build tools come from their lock, wheels only, with their hashes, and build without
# isolation, so that no build backend is fetched unlocked.
RUN pip install --no-cache-dir --only-binary=:all: --require-hashes -r requirements/build.txt \
 && python -m build --wheel --no-isolation \
 && python -m build --wheel --no-isolation --outdir dist providers/atlas
# The kerberos extra of the Atlas provider, as wheels, from its lock and with its hashes: gssapi and
# krb5 publish no Linux wheel and are built here from their sdists, by the locked Cython and
# without isolation, against the system's MIT Kerberos; every other wheel is the lock's own. The
# final stage reads them through a mount, so none of this stage enters the image.
# The apt packages are pinned to the versions of the base image's Debian release (CONTRIBUTING.md
# says how to move them with the base image).
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      gcc=4:14.2.0-1 libc6-dev=2.41-12+deb13u6 libkrb5-dev=1.21.3-5+deb13u2 \
 && rm -rf /var/lib/apt/lists/* \
 && pip wheel --no-cache-dir --no-deps --no-build-isolation --require-hashes \
      -r requirements/kerberos.txt -w /src/kerberos

FROM python:3.12.16-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016
LABEL org.opencontainers.image.title="akko-mcp-trino" \
      org.opencontainers.image.description="Read-only MCP server for Trino" \
      org.opencontainers.image.source="https://github.com/AKKO-p/akko-mcp-trino" \
      org.opencontainers.image.licenses="Apache-2.0"
RUN useradd --create-home --uid 10001 mcp
# The MIT Kerberos libraries that gssapi and krb5 load, for ATLAS_AUTH=kerberos; the base image
# has none of them. Then the security updates Debian published after the base image was built
# (OpenSSL, glibc, zstd, shadow), until a new base image carries them. Each package apt installs
# is pinned, its dependencies included.
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      libgssapi-krb5-2=1.21.3-5+deb13u2 libkrb5-3=1.21.3-5+deb13u2 \
      libk5crypto3=1.21.3-5+deb13u2 libkrb5support0=1.21.3-5+deb13u2 \
      libkeyutils1=1.6.3-6 libcom-err2=1.47.2-3+b12 \
      libssl3t64=3.5.10-1~deb13u1 openssl=3.5.10-1~deb13u1 openssl-provider-legacy=3.5.10-1~deb13u1 \
      libc6=2.41-12+deb13u6 libc-bin=2.41-12+deb13u6 libzstd1=1.5.7+dfsg-1+deb13u1 \
      login.defs=1:4.17.4-2+deb13u1 passwd=1:4.17.4-2+deb13u1 \
 && rm -rf /var/lib/apt/lists/*
COPY requirements/image.txt /tmp/requirements/
COPY --from=build /src/dist/*.whl /tmp/
# Every dependency comes from the lock, wheels only, at its exact version and with its hashes; the
# core and the Atlas provider are installed without dependencies. The kerberos extra comes from
# the wheels of the build stage only (--no-index), checked there against its lock. pip check fails
# the build if the lock misses a dependency that one of them or a locked package declares (not
# one an extra brings, such as the CLI of mcp[cli]). The Atlas provider is inactive: nothing is
# loaded unless MCP_CONTEXT_PROVIDERS names it.
RUN --mount=type=bind,from=build,source=/src/kerberos,target=/tmp/kerberos \
    pip install --no-cache-dir --only-binary=:all: --require-hashes -r /tmp/requirements/image.txt \
 && pip install --no-cache-dir --no-deps /tmp/akko_mcp_trino-*.whl /tmp/akko_mcp_trino_atlas-*.whl \
 && pip install --no-cache-dir --no-index --find-links /tmp/kerberos "akko-mcp-trino-atlas[kerberos]" \
 && pip check \
 && rm -r /tmp/*.whl /tmp/requirements
# The commit the image is built from (the release passes it), written in the package: the
# server's server_start audit line says it (`build`), and nothing at run time can change it.
ARG BUILD_COMMIT=""
RUN if [ -n "$BUILD_COMMIT" ]; then \
      python -c "import os, akko_mcp_trino.lifecycle as l; l.BUILD_FILE.write_text(os.environ['BUILD_COMMIT'])"; \
    fi
# glibc keeps a reserve of memory for each thread: with a thread a tool call, the answers of calls
# running at once would add up to several times what they weigh. Two reserves cost no speed here.
ENV MALLOC_ARENA_MAX=2
USER mcp
EXPOSE 3000 3001
HEALTHCHECK --interval=30s --timeout=3s CMD python -c "import urllib.request,os;urllib.request.urlopen(f'http://127.0.0.1:{os.environ.get(\"MCP_HEALTH_PORT\",\"3001\")}/health')"
CMD ["akko-mcp-trino"]
