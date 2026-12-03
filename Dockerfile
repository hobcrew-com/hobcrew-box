# Official Hermes image plus what this setup needs on top:
#   - sops and age: secrets are decrypted inside the container at start
#   - uv on PATH and the himalaya mail CLI: used by cron jobs
#
# The Hermes version is pinned here, so that every build of one commit gives
# the same agent. To upgrade Hermes, change the tag of the "pinned" stage below
# (see docs/installation.md, Releasing a new version); Dependabot opens a pull request for
# it when Hermes publishes a new one, which is why the tag is written out in a
# FROM line of its own. It is the -desktop variant: the same Hermes plus the
# packages for Bot Desktop (Xvnc, Xfce), so that a bot can have a screen of
# its own; the container has no sudo to add them later. HERMES_IMAGE_TAG
# overrides it for one build, e.g. v0.23.6 for an image without them; the
# pinned stage is then not used.
ARG HERMES_IMAGE_TAG=
ARG HERMES_BASE=${HERMES_IMAGE_TAG:+nousresearch/hermes-agent:}${HERMES_IMAGE_TAG:-pinned}
FROM nousresearch/hermes-agent:v0.23.6-desktop AS pinned
FROM ${HERMES_BASE}

# Keep the root entrypoint; s6 drops privileges for the runtime.
USER root

# Secrets are kept in git, encrypted with SOPS for an age key, and decrypted
# when the container starts. Checksums are the ones GitHub publishes for the
# release assets; the build fails if a download differs.
ARG SOPS_VERSION=3.13.3
ARG SOPS_SHA256=e5bec3346a873ae91d871550f3e698c1aad962aff462a080e40f25fde17fef6b
ADD --checksum=sha256:${SOPS_SHA256} --chmod=0755 \
    https://github.com/getsops/sops/releases/download/v${SOPS_VERSION}/sops-v${SOPS_VERSION}.linux.amd64 \
    /usr/local/bin/sops
ARG AGE_VERSION=1.3.2
ARG AGE_SHA256=cbe24006683f8eb669266162894b9a522a1af52f2665fbc63a4bb032ed26ac10
ADD --checksum=sha256:${AGE_SHA256} \
    https://github.com/FiloSottile/age/releases/download/v${AGE_VERSION}/age-v${AGE_VERSION}-linux-amd64.tar.gz \
    /tmp/age.tgz
RUN tar -xzf /tmp/age.tgz -C /usr/local/bin --strip-components=1 age/age age/age-keygen \
 && rm /tmp/age.tgz \
 && SOPS_DISABLE_VERSION_CHECK=1 sops --version \
 && age --version

# Cron jobs call `uv`; the base image ships it outside PATH.
RUN set -e; for tool in uv uvx; do \
      bin="$(ls /opt/hermes/tools/uv-*/"$tool" | head -n1)"; \
      ln -s "$bin" "/usr/local/bin/$tool"; \
    done; uv --version

# The agent's web backend (plugins/hobcrew_box): web_search through the SearXNG
# in compose.yaml, web_extract reading pages on this server, so no outside
# service sees what the agent looks up or reads. It goes where Hermes keeps its
# own web backends and loads like one of them; install.sh selects it
# (web.backend: hobcrew-box). trafilatura and markdownify turn pages into
# markdown; pypdf, for PDFs, is in the image already. The build fails if the
# plugin no longer loads in a newer Hermes; adapt it then.
RUN uv pip install --quiet --python /opt/hermes/.venv/bin/python \
      trafilatura==2.3.1 markdownify==1.2.3 beautifulsoup4==4.15.0
COPY plugins/hobcrew_box /opt/hermes/plugins/web/hobcrew_box
RUN cd /opt/hermes && home="$(mktemp -d)" \
 && HERMES_HOME="$home" HOME="$home" .venv/bin/python -W ignore -c 'from hermes_cli.plugins import discover_plugins; discover_plugins(force=True); from agent.web_search_registry import get_provider; p = get_provider("hobcrew-box"); assert p is not None and p.supports_extract(), p; import trafilatura, markdownify, pypdf' \
 && rm -rf "$home"

# pnpm, which Hermes wants in the data directory (<data>/.hermes/tools) and
# warns about on every start until it is there. Every new server used to
# download it during its setup; install.sh copies this one into a new data
# directory instead: made by the same Hermes, so the version it asks for, and
# with the facts.json that records it (Hermes deletes tools it has no record
# of). The build fails if Hermes stops putting them there; adapt it then.
RUN home="$(mktemp -d)" \
 && HERMES_HOME="$home" HOME="$home" /opt/hermes/.venv/bin/hermes pm install pnpm \
 && grep -q '"pnpm"' "$home/tools/facts.json" \
 && ls -d "$home"/tools/pnpm-* >/dev/null \
 && rm -f "$home/tools/.install.lock" \
 && mv "$home/tools" /opt/hobcrew-box-tools \
 && rm -rf "$home" \
 && chmod -R a+rX /opt/hobcrew-box-tools

# Mail CLI used by cron jobs. The checksum is the one GitHub publishes for the
# release asset; the build fails if the download differs.
ARG HIMALAYA_VERSION=1.2.0
ARG HIMALAYA_SHA256=e04e6382e3e664ef34b01afa1a2216113194a2975d2859727647b22d9b36d4e4
ADD --checksum=sha256:${HIMALAYA_SHA256} \
    https://github.com/pimalaya/himalaya/releases/download/v${HIMALAYA_VERSION}/himalaya.x86_64-linux.tgz \
    /tmp/himalaya.tgz
RUN tar -xzf /tmp/himalaya.tgz -C /usr/local/bin himalaya \
 && rm /tmp/himalaya.tgz \
 && himalaya --version

# Hermes zstd-compresses request bodies for chatgpt.com/backend-api/codex, and
# that backend answers some of them (seen only above 128 KiB) with
# HTTP 400 {"detail":"Bad Request"}; the same body uncompressed is accepted.
# There is no setting for it, so make the codec import fail: Hermes then sends
# plain JSON. The build fails if this no longer applies to a newer Hermes;
# check whether the workaround is still needed and drop or adapt it.
RUN set -e; f=/opt/hermes/agent/codex_headers.py; \
    grep -q '^        from compression import zstd$' "$f"; \
    sed -i 's/^        from compression import zstd$/        raise ImportError("zstd request compression is disabled, see Dockerfile")/' "$f"; \
    cd /opt/hermes && .venv/bin/python -c 'from agent.codex_headers import codex_request_compression_hooks as hooks; assert hooks("https://chatgpt.com/backend-api/codex") is None and hooks("https://chatgpt.com/backend-api/codex", async_mode=True) is None'

# A bot's screen (Bot Desktop) is refused while less memory is free than
# bot_desktop.min_free_memory_mb, and Hermes' default of 1536 rarely passes on
# a 4 GB server. Every bot has a config.yaml of its
# own and a bot can be created at any time, so the limit cannot be written to
# the configs once: the default itself is lowered here, in both places Hermes
# keeps it. A value in a bot's config.yaml still takes precedence. The build
# fails if this no longer applies to a newer Hermes; adapt it then.
RUN set -e; r=/opt/hermes/bots/desktop/resources.py; d=/opt/hermes/hermes_cli/config_defaults.py; \
    if [ ! -f "$r" ]; then r=/opt/hermes/tools/bot_desktop/resources.py; fi; \
    grep -q '^DEFAULT_MIN_FREE_MB = 1536$' "$r"; \
    grep -q '^        "min_free_memory_mb": 1536,$' "$d"; \
    sed -i 's/^DEFAULT_MIN_FREE_MB = 1536$/DEFAULT_MIN_FREE_MB = 400/' "$r"; \
    sed -i 's/^        "min_free_memory_mb": 1536,$/        "min_free_memory_mb": 400,/' "$d"; \
    cd /opt/hermes && home="$(mktemp -d)" \
 && HERMES_HOME="$home" HOME="$home" .venv/bin/python -c 'from tools.bot_desktop.resources import min_free_mb; assert min_free_mb() == 400, min_free_mb()' \
 && rm -rf "$home"

COPY --chmod=0755 docker/secrets-entrypoint.sh /usr/local/bin/secrets-entrypoint
COPY --chmod=0755 docker/apps-secrets.sh /usr/local/bin/hobcrew-apps-secrets

# App secrets for the Hobs (plugins/hobcrew_secrets): environment variables
# for their commands, browser sign-ins, values masked in tool output. Loads
# in every profile like a bundled backend. The build fails if it no longer
# loads in a newer Hermes; adapt it then.
COPY docker/browser_handoff /opt/hermes/hobcrew_browser_handoff
COPY docker/important_messages /opt/hermes/hobcrew_important_messages
COPY plugins/hobcrew_secrets /opt/hermes/plugins/hobcrew/secrets
RUN cd /opt/hermes && home="$(mktemp -d)" \
 && HERMES_HOME="$home" HOME="$home" .venv/bin/python -W ignore -c 'from hermes_cli.plugins import discover_plugins, get_plugin_manager; discover_plugins(force=True); p = get_plugin_manager()._plugins.get("hobcrew/secrets"); assert p is not None and p.enabled and not p.error, p; from tools.registry import registry; assert registry.get_entry("hobcrew_secrets") is not None and registry.get_entry("hobcrew_browser_handoff") is not None' \
 && rm -rf "$home"

# A private web viewer on the existing Webapp listener. noVNC is pinned to a
# verified upstream release and served locally, including its licensing files.
ADD --checksum=sha256:b1003a11b6e6e8d8f7f5e5586daae7f8ca651d8aee0aa155ff9ac841c48f52c6 \
    https://codeload.github.com/novnc/noVNC/tar.gz/refs/tags/v1.7.0 /tmp/hobcrew-novnc.tar.gz
RUN set -e; viewer=/opt/hermes/hobcrew_browser_handoff/static/novnc; mkdir -p "$viewer"; \
    tar -xzf /tmp/hobcrew-novnc.tar.gz -C "$viewer" --strip-components=1 \
      noVNC-1.7.0/core noVNC-1.7.0/vendor noVNC-1.7.0/AUTHORS noVNC-1.7.0/LICENSE.txt noVNC-1.7.0/docs; \
    test -r "$viewer/core/rfb.js"; rm /tmp/hobcrew-novnc.tar.gz; \
    /opt/hermes/.venv/bin/python /opt/hermes/hobcrew_browser_handoff/install.py
RUN /opt/hermes/.venv/bin/python /opt/hermes/hobcrew_important_messages/install.py

# The image also carries the files a server needs around the containers
# (compose.yaml, the scripts, the systemd units), so that an installation
# needs nothing but this image: docker/extract.sh copies them to the host.
# Only what is listed here goes in; instance/ never does (see .dockerignore).
COPY --chmod=0755 docker/extract.sh /usr/local/bin/hobcrew-box-extract
COPY compose.yaml install.sh setup.sh pair.sh check.sh sops.sh update.sh Dockerfile README.md LICENSE.md /opt/hobcrew-box/
COPY backup /opt/hobcrew-box/backup
COPY caddy /opt/hobcrew-box/caddy
COPY deploy /opt/hobcrew-box/deploy
COPY docs /opt/hobcrew-box/docs
COPY docker /opt/hobcrew-box/docker
COPY installer /opt/hobcrew-box/installer
COPY instance.example /opt/hobcrew-box/instance.example
COPY lib /opt/hobcrew-box/lib
COPY monitor /opt/hobcrew-box/monitor
# A local build on the host (no HOBCREW_BOX_IMAGE) needs the plugin, too.
COPY plugins /opt/hobcrew-box/plugins
# compose.yaml mounts searxng/settings.yml into the SearXNG container. A path
# missing on the host would become an empty directory there, and SearXNG
# would refuse to start.
COPY searxng /opt/hobcrew-box/searxng
COPY server /opt/hobcrew-box/server
COPY skin /opt/hobcrew-box/skin
# A published image knows its own name: release.env tells the scripts on the
# host which image to run, instead of building one there. Empty for a local
# build, which then keeps the name hermes-agent-local.
ARG HOBCREW_BOX_IMAGE=
# It also names the release and the Hermes version in it, for check.sh and
# update.sh.
RUN if [ -n "$HOBCREW_BOX_IMAGE" ]; then \
      hermes="$(HOME=/tmp /opt/hermes/bin/hermes --version 2>/dev/null | grep -o 'v[0-9][0-9.]*' | head -n1)" \
      && [ -n "$hermes" ] \
      && printf '# Written when the image was published; read by install.sh, compose, check.sh and update.sh.\nHOBCREW_BOX_IMAGE=%s\nHOBCREW_BOX_VERSION=%s\nHERMES_VERSION=%s\n' \
           "$HOBCREW_BOX_IMAGE" "${HOBCREW_BOX_IMAGE##*:}" "$hermes" > /opt/hobcrew-box/release.env; \
    fi
LABEL org.opencontainers.image.source="https://github.com/hobcrew-com/hobcrew-box" \
      org.opencontainers.image.licenses="FSL-1.1-ALv2"
ENTRYPOINT ["/usr/local/bin/secrets-entrypoint"]
CMD []
