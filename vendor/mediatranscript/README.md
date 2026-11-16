# mediatranscript

`mediatranscript` is an asynchronous MCP server for media links supported by yt-dlp. It checks for usable manual or automatic subtitles first. When a suitable subtitle track exists, the job finishes without downloading audio or loading Whisper. The CPU Whisper fallback is used only when subtitles are unavailable or `force_whisper=true` is requested.

The server is designed to run on the Oracle ARM64 host and on bare metal. A job returns immediately with a `job_id`; a persistent SQLite worker owns the queue independently of MCP sessions, so disconnecting a client does not cancel work. `get_status` reports progress and `get_transcript` reads the finished result in pages with text, SRT, VTT or JSON output.

The repository uses the hardlinked `config.sh` from `safrano9999/SCRIPTS` as its configuration source of truth. Run `./config.sh` to create generated environment and container files. `./setup.sh` then renders a bare-metal user service and prints the `ln -sfn` commands for either that service or the generated Quadlet. It does not pull images, build containers or start services.

## Local setup

Install Python 3.12+, Node.js and ffmpeg. Create a virtual environment and install the application and the pinned Supergateway runtime:

```bash
python3 -m venv .venv
.venv/bin/pip install .
npm ci --omit=dev
./config.sh --no-container
```

Set a real `MEDIATRANSCRIPT_BEARER` in the generated environment file before starting HTTP mode. Run `.venv/bin/mediatranscript migrate` once, `.venv/bin/mediatranscript stdio` for a trusted stdio client, or `.venv/bin/mediatranscript serve` for Streamable HTTP at `/mcp` with a public `/health` endpoint. `serve` supervises the queue worker; direct stdio mode starts one when needed.

SQLite stores job state in `MEDIATRANSCRIPT_DB_PATH`; transcript JSON and temporary downloads live under `MEDIATRANSCRIPT_DATA_DIR`. Whisper models are cached under `MEDIATRANSCRIPT_MODEL_DIR`. All three directories should be backed up together when SQLite is in use.

## Container

The Containerfile uses the existing Fedora 45 Safrano runtime image as its parent. The Fedora cascade pin remains `2026.9.17.6`; the application image itself is published as `ghcr.io/safrano9999/mediatranscript:latest` plus a release tag. Builds, image tests and GHCR publication run only on GitHub-hosted Actions through the repository workflow. Local deployment uses the Smart1 inventory and update flow.

The container has no host port by default and joins the `rafael` network. `MEDIATRANSCRIPT_PUBLISH_PORT` can be set in `container.example` when a direct host publication is explicitly needed.

## Security and limits

Only HTTP(S) URLs are accepted. Resolution to loopback, private, link-local, reserved, multicast or unspecified addresses is rejected. Duration and download-size limits are enforced before the Whisper path. Bearer authentication is required for HTTP MCP access. URLs, subtitles and transcripts are treated as untrusted content.
