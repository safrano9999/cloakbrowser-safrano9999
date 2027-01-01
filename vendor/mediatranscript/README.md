# mediatranscript

`mediatranscript` is an asynchronous MCP server for media links supported by yt-dlp. It checks for usable manual or automatic subtitles first. When a suitable subtitle track exists, the job finishes without downloading audio or loading Whisper. The CPU Whisper fallback is used only when subtitles are unavailable or `force_whisper=true` is requested.

## Current release

**2026.11.1** · [GitHub release](https://github.com/safrano9999/mediatranscript/releases/tag/2026.11.1)

Published images: `ghcr.io/safrano9999/mediatranscript:2026.11.1` and `ghcr.io/safrano9999/mediatranscript:latest`.

The server is designed to run on the Oracle ARM64 host and on bare metal. A job returns immediately with a `job_id`; a persistent SQLite worker owns the queue independently of MCP sessions, so disconnecting a client does not cancel work. `get_status` reports progress and `get_transcript` returns the whole result by default as text, SRT, VTT or JSON.

The repository uses the hardlinked `config.sh` from `safrano9999/SCRIPTS` as its configuration source of truth. Run `./config.sh` to create generated environment and container files. `./setup.sh` then renders a bare-metal user service and prints the `ln -sfn` commands for either that service or the generated Quadlet. It does not pull images, build containers or start services.

## Read a transcript

Call `guide()` for the [complete tool reference and examples](src/mediatranscript/guide.md).
Once `get_status` reports `done`, call `get_transcript(job_id="…")` for the full text in one response.
The explicit equivalent is `get_transcript(job_id="…", full=true)`.
For a smaller response, pass `limit=100` and use the returned `next_offset` for the next page.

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

The Containerfile uses the same official Fedora 45 base as `core-pre` (`registry.fedoraproject.org/fedora:45` at its reviewed digest); it does not build on or modify a `fedora45-ai-safrano9999` image. The application image itself is published as `ghcr.io/safrano9999/mediatranscript:latest` plus a release tag. Builds, image tests and GHCR publication run only on GitHub-hosted Actions through the repository workflow. Local deployment uses the Smart1 inventory and update flow.

The container has no host port by default and joins the `rafael` network. `MEDIATRANSCRIPT_PUBLISH_PORT` can be set in `container.example` when a direct host publication is explicitly needed.

## Security and limits

Only HTTP(S) URLs are accepted. Resolution to loopback, private, link-local, reserved, multicast or unspecified addresses is rejected. Duration and download-size limits are enforced before the Whisper path. Bearer authentication is required for HTTP MCP access. URLs, subtitles and transcripts are treated as untrusted content.

## Subtitle languages and browser cookies

Set `MEDIATRANSCRIPT_SUBTITLE_LANGUAGES=de,en` to try German before English when the requested language is `auto`. Within each language, manual subtitles take precedence over automatic captions. If no preferred track matches, the worker uses Whisper with automatic speech language detection. An empty list restores provider track order. Pass an explicit language such as `language="fr"` to the MCP tool to override the list for one job.

For authenticated downloads, set `MEDIATRANSCRIPT_COOKIE_BROWSER` to `librewolf` or `chromium` and `MEDIATRANSCRIPT_COOKIE_PROFILE` to an absolute profile directory readable by the worker. The default is `none`. For a container, bind-mount a dedicated signed-in profile read-only, for example `/absolute/host/profile:/run/media-profile:ro`, and use `/run/media-profile` as the profile path. LibreWolf uses yt-dlp's Firefox cookie reader. Chromium cookies encrypted with a desktop keyring also require the corresponding keyring to be available to yt-dlp. These settings apply to metadata, subtitle and audio requests.

## Choose a transcription backend

Set the optional `backend` argument on `mediatranscript_start_transcription`. The default `auto` tries subtitles and then uses `MEDIATRANSCRIPT_AUTO_BACKEND` (whisper by default). Select `whisper` for direct local speech recognition or `azure` to download the audio and send it as MP3 to Azure Speech. Both explicit backends skip subtitles. An Azure request requires `MAI_TRANSCRIBE_API_KEY` and the matching resource region. Configure the key in the private service environment. The API key and browser cookies are never included in the MCP tool arguments. The configured file size limit applies to the encoded MP3. Progress and timestamped results are available through the existing job tools.
