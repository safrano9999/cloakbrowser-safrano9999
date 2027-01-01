# syntax=docker/dockerfile:1.7
# The image is intentionally built only by the manual GitHub Actions workflow.

ARG LEGACY_ARCH=amd64

FROM ghcr.io/astral-sh/uv:0.13.8 AS uv

FROM scratch AS legacy-amd64
ADD --checksum=sha256:4a12bcde95fa1bb1beef2b41ab5e5c27c36be78e3be3d0dac8c64d705216670e \
    https://github.com/CloakHQ/CloakBrowser/releases/download/chromium-v146.0.7680.177.5/cloakbrowser-linux-x64.tar.gz \
    /legacy.tar.gz

FROM scratch AS legacy-arm64
ADD --checksum=sha256:8b71ce53b4fd131327331a31fba3835d71882d19bfaabde78dd0f5390bd16f45 \
    https://github.com/CloakHQ/CloakBrowser/releases/download/chromium-v146.0.7680.177.3/cloakbrowser-linux-arm64.tar.gz \
    /legacy.tar.gz

FROM legacy-${LEGACY_ARCH} AS legacy

FROM docker.io/swimmwatch/cloakbrowser-mcp:latest

USER root
WORKDIR /opt/cloakbrowser-bridge

RUN apt-get update \
 && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
      ca-certificates python3 python3-pip tar novnc x11vnc xvfb xauth x11-utils openbox ffmpeg libgomp1 \
 && rm -rf /var/lib/apt/lists/*

COPY --from=legacy /legacy.tar.gz /tmp/cloakbrowser-legacy.tar.gz
RUN install -d -m 0755 /opt/cloakbrowser-146 \
 && tar -xzf /tmp/cloakbrowser-legacy.tar.gz -C /opt/cloakbrowser-146 \
 && rm -f /tmp/cloakbrowser-legacy.tar.gz \
 && legacy_bin="$(find /opt/cloakbrowser-146 -type f -perm /111 \( -name chrome -o -name chromium -o -name cloakbrowser \) -print -quit)" \
 && test -n "$legacy_bin" \
 && ln -s "$legacy_bin" /opt/cloakbrowser-146/cloakbrowser

# Download the signed build with the upstream installer. Only the extracted
# browser enters the image. License metadata and download state stay on tmpfs.
ENV CLOAK_LATEST_VERSION=159.0.8154.58.4
RUN --mount=type=secret,id=CLOAKBROWSER_LICENSE_KEY,required=true \
    --mount=type=tmpfs,target=/tmp/pro-installer <<'SH'
set -eu
export HOME=/tmp/pro-installer CLOAKBROWSER_CACHE_DIR=/tmp/pro-installer/cache
export CLOAKBROWSER_AUTO_UPDATE=false
unset CLOAKBROWSER_BINARY_PATH
cd /opt/cloakbrowser-mcp
node --input-type=module <<'JS'
import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import { ensureBinary } from 'cloakbrowser';
const version = process.env.CLOAK_LATEST_VERSION;
const license = readFileSync('/run/secrets/CLOAKBROWSER_LICENSE_KEY', 'utf8').trim();
if (!license) throw new Error('Missing Pro build license');
const binary = await ensureBinary(license, version);
const expected = join(process.env.CLOAKBROWSER_CACHE_DIR, 'chromium-' + version + '-pro', 'chrome');
if (binary !== expected) throw new Error('The installer returned an unexpected Chromium build');
JS
build_dir="chromium-${CLOAK_LATEST_VERSION}-pro"
install -d /opt/cloakbrowser-pro
cp -a "$CLOAKBROWSER_CACHE_DIR/$build_dir" /opt/cloakbrowser-pro/
"/opt/cloakbrowser-pro/$build_dir/chrome" --version | grep -F "${CLOAK_LATEST_VERSION%.*}"
SH

COPY --from=uv /uv /usr/local/bin/uv
COPY vendor/mediatranscript /opt/mediatranscript-source
COPY media-constraints.txt /opt/mediatranscript-constraints.txt
RUN export UV_CACHE_DIR=/tmp/mediatranscript-build-cache \
      UV_PYTHON_INSTALL_DIR=/opt/mediatranscript-python \
      UV_PYTHON_BIN_DIR=/opt/mediatranscript-python/bin \
 && uv python install 3.12 \
 && uv venv --python 3.12 /opt/mediatranscript-venv \
 && uv pip install --no-cache --python /opt/mediatranscript-venv/bin/python \
      --constraint /opt/mediatranscript-constraints.txt /opt/mediatranscript-source \
 && uv cache clean \
 && chmod -R a+rX /opt/mediatranscript-python /opt/mediatranscript-venv /opt/mediatranscript-source \
 && install -d -o node -g node -m 0755 /home/node/.cache /home/node/.cache/ms-playwright

COPY pyproject.toml README.md ./
COPY scripts/patch_readonly_tabs.py ./patch_readonly_tabs.py
RUN python3 patch_readonly_tabs.py /opt/cloakbrowser-mcp/node_modules
COPY src ./src
RUN python3 -m pip install --break-system-packages --no-cache-dir --no-compile . \
 && install -d -m 0700 /data/profiles/latest /data/profiles/146 /data/cache/146 /data/claude-memory \
      /data/mediatranscript/data /data/mediatranscript/models /data/mediatranscript/sqlite \
 && install -d -o node -g node -m 0700 /run/cloakbrowser \
 && chown -R node:node /opt/cloakbrowser-bridge /opt/cloakbrowser-146 /data

ENV HOME=/home/node \
    CLOAK_HTTP_HOST=0.0.0.0 \
    CLOAK_HTTP_PORT=8000 \
    CLOAK_HTTP_PATH=/mcp \
    CLOAK_HTTP_SOCKET=/run/cloakbrowser/mcp.sock \
    CLOAK_LATEST_COMMAND="node /opt/cloakbrowser-mcp/dist/cli.js" \
    CLOAK_LEGACY_COMMAND="node /opt/cloakbrowser-mcp/dist/cli.js" \
    CLOAK_LATEST_PROFILE_ROOT=/data/profiles/latest \
    CLOAK_LEGACY_PROFILE_ROOT=/data/profiles/146 \
    CLOAK_LATEST_CACHE_ROOT=/home/node/.cloakbrowser \
    CLOAK_LEGACY_CACHE_ROOT=/data/cache/146 \
    CLOAK_LEGACY_BINARY_PATH=/opt/cloakbrowser-146/cloakbrowser \
    CLOAK_DEFAULT_ENGINE=latest \
    CLOAK_AUTO_FALLBACK=true \
    CLOAK_ALLOW_UNSAFE_CODE=false \
    CLOAK_SESSION_IDLE_SECONDS=900 \
    CLOAK_RELEASE_ON_MCP_DELETE=false \
    CLOAK_NOVNC_ENABLED=false \
    CLOAK_NOVNC_HOST=0.0.0.0 \
    CLOAK_NOVNC_PORT=8080 \
    CLOAK_NOVNC_RESOLUTION=1440x900 \
    AGI_MEMORY_SOCKET=/data/claude-memory/memory.sock \
    AGI_MEMORY_DB=/data/claude-memory/memory.sqlite3 \
    CLOAK_MEDIATRANSCRIPT_ENABLED=true \
    CLOAK_MEDIATRANSCRIPT_PYTHON=/opt/mediatranscript-venv/bin/python \
    MEDIATRANSCRIPT_DATA_DIR=/data/mediatranscript/data \
    MEDIATRANSCRIPT_MODEL_DIR=/data/mediatranscript/models \
    MEDIATRANSCRIPT_DB_PATH=/data/mediatranscript/sqlite/jobs.sqlite3 \
    MEDIATRANSCRIPT_MODEL=small \
    MEDIATRANSCRIPT_AUTO_BACKEND=azure,whisper \
    MAI_TRANSCRIBE_MODEL=MAI-Transcribe-2 \
    MAI_TRANSCRIBE_REGION=northeurope \
    MAI_TRANSCRIBE_API_VERSION=2025-10-15 \
    MAI_TRANSCRIBE_MAX_FILE_SIZE=26214400 \
    MEDIATRANSCRIPT_LANGUAGE=auto \
    MEDIATRANSCRIPT_CPU_THREADS=2 \
    MEDIATRANSCRIPT_WORKERS=1 \
    MEDIATRANSCRIPT_USE_SUBTITLES_FIRST=true \
    MEDIATRANSCRIPT_RETENTION_DAYS=30 \
    CLOAKBROWSER_AUTO_UPDATE=false

VOLUME ["/data"]
EXPOSE 8000 8080

# Replace the base image's launcher-socket probe: this image owns an HTTP bridge.
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD ["python3", "-m", "cloakbrowser_bridge.healthcheck"]

USER node
ENTRYPOINT ["/usr/local/bin/tini", "-s", "--", "python3", "-m", "cloakbrowser_bridge"]
CMD []

