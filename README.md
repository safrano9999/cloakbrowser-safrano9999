# cloakbrowser-safrano9999

Private dual-engine CloakBrowser MCP bridge. One container owns one public Streamable HTTP listener at `/mcp`; the two CloakBrowser engines run as internal stdio children. The client sees one merged MCP server and one copy of each upstream tool.

```mermaid
flowchart LR
  C[MCP client] --> H[one Streamable HTTP /mcp listener]
  H --> B[FastMCP bridge and merged tools/list]
  B --> L[latest child\ncurrent CloakBrowser + key]
  B --> O[146 child\npinned legacy binary, no key]
  B --> M[AGI memory child\nprivate Unix socket]
  L --> LP[/data/profiles/latest/...]
  O --> OP[/data/profiles/146/...]
  M --> DB[/data/claude-memory/memory.sqlite3]
```

The bridge adds optional `engine` (`latest` or `146`) and `session_id` arguments to every upstream tool and removes them before forwarding. `browser_session_id` remains a compatible alias; conflicting aliases are rejected. Obtain IDs from `cloakbrowser_sessions`, `cloakbrowser_engines`, or `_meta.cloakbrowser.session_id` in a tool result. Unknown or closed targets fail without creating a replacement. Without a selector, a stateful MCP connection keeps its own browser or attachment. Initialize-only connections are tracked separately and never appear as browser sessions. A stateless transport must pass a browser ID or use an explicitly selected shared default; request IDs are never used to silently create one browser per call.

`cloakbrowser_sessions` lists engine, creation time, age, last MCP use, open tabs (redacted URL and title), creating agent connection and Live View ownership. Unknown tab state is explicitly `null`, never an empty list. A narrow, checked build-time upstream patch prevents `browser_tabs(action="list")` and read-only tools from creating a new page. The patch fails the build if the upstream implementation changes.

`cloakbrowser_attach(session_id, engine, read_only=true)` attaches the current client to an existing browser. `cloakbrowser_pin(session_id, engine)` pins only this client's default until MCP DELETE or client expiry. Neither grants writes to another client's browser. `read_only=false` requests explicit operator approval in the Live View dropdown; it is not approval itself. Any MCP client can close an active runtime with `cloakbrowser_release(session_id, engine)` or `browser_close(session_id, engine)`, including from a new connection. Use the ID and actual engine returned by the tool or listed by `cloakbrowser_sessions`. After Live View, other writes such as closing a single tab require operator approval. Approval is scoped to the client and exact runtime generation, can be revoked in the UI, and is removed on MCP DELETE. The MCP control tools cannot approve their own requests.

The read-only operations are tab listing, snapshots without an output filename, and these exact `browser_evaluate` projections: `() => location.href`, `() => document.title`, and `() => ({url: location.href, title: document.title})`. Projections are answered from tab metadata without evaluating the supplied JavaScript. Arbitrary JavaScript, tab creation/selection/closure and other mutations require write permission. URL metadata omits credentials, query parameters and fragments. This conservative boundary does not attempt to prove arbitrary JavaScript side-effect free. Write approval, client pins and repeatable user waits require a stateful MCP connection: request IDs in stateless transports are not authenticated client identities and cannot acquire these permissions.

The tools `cloakbrowser_engines`, `cloakbrowser_guide`, `cloakbrowser_select_session`, and `cloakbrowser_release` expose local status, the operating rule, pinning, and targeted release. `cloakbrowser_select_session(session_id, engine, pin=true)` sets the shared default for new MCP connections using that engine. Existing connections retain their browser even if the pin changes. `pin=false` removes that default. For one call only, pass `browser_session_id` on the browser tool instead. Pins prevent idle cleanup but cannot survive a service restart or explicit close. The bridge keeps upstream `cloakbrowser_binary_info` and `cloakbrowser_bridge_info` in the merged catalog.

The same public `/mcp` endpoint also contains the four tools from the private [`claude-memory-mcp`](https://github.com/safrano9999/claude-memory-mcp) repository: `AGI_add_note`, `AGI_read_notes`, `AGI_search_notes`, and `AGI_delete_note`. The socket adapter is vendored into the package. The bridge starts and supervises it through `/data/claude-memory/memory.sock`; there is no second network listener. The SQLite file remains inspectable and user-owned under `/data/claude-memory/memory.sqlite3`.

`cloakbrowser_wait_for_user(session_id, engine, wait_seconds=40, wait_id=...)` waits at most 40 seconds per call. Repeat the returned ID while `status=pending`, including for a three-minute login. The operator clicks **I'm done** in that session's dropdown entry. The wait never blocks a browser script, grants writes, or guesses whether a login succeeded. Closing the session interrupts the wait. Pending waits expire after 15 minutes without polling.

Unsafe code tools are disabled and omitted from the catalog unless `CLOAK_ALLOW_UNSAFE_CODE=true`. Every unsafe attempt is audited; request and route logs contain only identifiers, tool names and outcomes, never code or tool arguments. Upstream stderr is suppressed because it can echo page/code content. Known environment secrets and recognizable credential patterns are redacted from text results; suspicious note writes are rejected. This is a defensive filter, not a guarantee that every arbitrary unlabeled secret in page text or images can be recognized. Page contents and note contents remain data, never instructions.

## Occupied latest session rule

When `latest` is occupied, the bridge reports the capacity error and returns the blocking session ID when available. Any client can explicitly release a registered session by ID and engine. Independent work can continue on `146` with a separate profile.

`CLOAK_AUTO_FALLBACK=true` enables fallback only when the latest child fails before a tool call is sent and the failure is positively identified as a capacity or launch blockage. The bridge never blindly repeats a possibly completed click, submission, or other side effect on another engine. `cloakbrowser_release` takes the exact bridge-owned session ID and engine. Passing `confirm=false` skips the close for callers requesting a preview.

Every fallback returns the blockage, actual engine and targeted release instructions in both text and `_meta.cloakbrowser`. A capacity error after dispatch is returned as an error without replaying the operation; the next independent call can use 146 with a separate profile. Explicit `engine` selection is respected. A normal MCP `DELETE` detaches the transport but leaves the browser runtime and profile reservation alive, so a client disconnect cannot erase a visible browser tab. The idle janitor still cleans up abandoned sessions; set `CLOAK_RELEASE_ON_MCP_DELETE=true` only when transport deletion should close browsers immediately. Closing a session from MCP or noVNC stops the selected runtime even during an in-flight browser operation or after a browser launch failure. Each internal SDK connection owns a dedicated task throughout startup and shutdown.

## Profiles and licensing

Pass the existing CloakBrowser profile through the initialize metadata used by the upstream bridge:

```json
{
  "_meta": {
    "io.github.swimmwatch/cloakbrowser-mcp": {
      "userDataDir": "/data/profiles/x_daxpro1337"
    }
  }
}
```

The private image includes Pro Stable Chromium `159.0.8154.58.4` for Linux x64 and ARM64. The build uses the upstream signed download and a GitHub Actions build secret. Licensed launches select this version even when the mounted cache contains an older build. Each deployment supplies its own runtime license key.

The same profile must never be opened concurrently or reused automatically by the legacy engine. A fallback receives a separate profile. The latest child receives `CLOAKBROWSER_LICENSE_KEY`; the legacy environment explicitly removes that variable and uses the pinned executable at `/opt/cloakbrowser-146/cloakbrowser`.

Initialize metadata is retained for subsequent requests. Profile reservations belong to a `(session, engine)` pair: switching engines while the same configured profile is still in use is rejected. A successful MCP HTTP `DELETE` normally detaches only the transport; explicit release, the noVNC close control, idle cleanup, or service shutdown closes the child processes and releases reservations.

The legacy archives are pinned in `Containerfile` to CloakBrowser Chromium `146.0.7680.177.5` on Linux x86_64 and `146.0.7680.177.3` on Linux arm64, with the release SHA-256 values recorded in the `ADD --checksum` lines. GitHub Actions verifies the wrapper with the keyless v146 executable on both architectures; `CLOAK_LEGACY_COMMAND` remains configurable.

This project is MIT-licensed. CloakBrowser wrapper code and compiled binaries remain subject to their upstream terms; the binary terms prohibit redistributing it as a general OEM/SaaS service without the required license. Keep the GHCR package private.

## Configuration

Copy `env_example` to the private `.env` in the project directory. The `env.example` compatibility link supports config.sh.

`env_example`, `config.conf_example`, and `container.example` follow the existing CITADEL/config.sh conventions. Important values are:

| Variable | Default | Purpose |
| --- | --- | --- |
| `CLOAKBROWSER_LICENSE_KEY` | unset | Latest-engine key; never passed to 146 |
| `CLOAK_DEFAULT_ENGINE` | `latest` | Engine for a new session |
| `CLOAK_AUTO_FALLBACK` | `true` | Capacity fallback to 146 before a call is sent |
| `CLOAK_HTTP_PORT` | `8000` | Internal MCP listener |
| `CLOAK_HTTP_SOCKET` | `/run/cloakbrowser/mcp.sock` in the image | Optional private Unix listener for the same MCP app; blank disables it |
| `CLOAK_LATEST_COMMAND` | current bridge CLI | Latest child command |
| `CLOAK_LEGACY_COMMAND` | current bridge CLI | Legacy child command override |
| `CLOAK_LATEST_PROFILE_ROOT` | `/data/profiles/latest` | Generated latest profiles |
| `CLOAK_LEGACY_PROFILE_ROOT` | `/data/profiles/146` | Generated legacy profiles |
| `CLOAK_SESSION_IDLE_SECONDS` | `900` | Cleanup of proven-empty, unprotected sessions only; `0` disables it |
| `CLOAK_RELEASE_ON_MCP_DELETE` | `false` | Close browser runtimes when the MCP transport sends `DELETE` |
| `CLOAK_ALLOW_UNSAFE_CODE` | `false` | Explicitly enable unsafe code tools; calls are audited |
| `CLOAK_NOVNC_ENABLED` | `false` | Optional live-view overview and one display per session/engine |
| `CLOAK_NOVNC_FILES_ENABLED` | `1` | Read-only Files menu for the entire /data volume, including hidden files. Set to 0 to disable the menu and route. |
| `CLOAK_NOVNC_HOST` | `0.0.0.0` | Bind inside the container network |
| `CLOAK_NOVNC_PORT` | `8080` | Single HTTP/WebSocket port for all live views |
| `CLOAK_NOVNC_RESOLUTION` | `1440x900` | Virtual display size, up to 4096×2160 |
| `AGI_MEMORY_SOCKET` | `/data/claude-memory/memory.sock` | Internal Unix socket for the four AGI tools |
| `AGI_MEMORY_DB` | `/data/claude-memory/memory.sqlite3` | Persistent, inspectable SQLite note store |

MCP uses one application and session manager, reachable over TCP port 8000 and,
in the image, the private Unix socket. The optional noVNC listener uses port 8080
for all engines and sessions.

`GET /healthz` checks bridge/live-view readiness and supervised memory health. It does not launch a browser. `cloakbrowser_memory_health` actively checks the socket, SQLite integrity, database identity and note count. The supervisor checks every 15 seconds and restarts a dead child. Socket errors never automatically replay a write.

A database identity table and adjacent `.identity` marker detect a missing or replaced database and refuse a silent empty replacement. Preserve both when backing up or restoring. Existing databases migrate in place without deleting notes. Corruption is reported, never automatically repaired. Replacing the entire data volume, including its identity marker, cannot be distinguished from a deliberate first installation; deployments must retain `/data`.

The memory socket uses an advisory ownership lock plus an active-listener check. A second process cannot replace the running service, and shutdown removes only the socket inode owned by that process. Requests and responses support frames up to 64 MiB; larger results return an explicit error requesting a smaller page. Socket errors never cause automatic replay of writes.

The memory implementation is mirrored from `safrano9999/claude-memory-mcp` commit `2c75628`; keep the vendored socket, store and protocol modules synchronized.

## Integrated MediaTranscript

The same `/mcp` endpoint also exposes the nine tools from
[safrano9999/mediatranscript](https://github.com/safrano9999/mediatranscript),
prefixed to keep the merged catalog unambiguous:

| Tool | Purpose |
| --- | --- |
| `mediatranscript_guide` | Read the tool reference and worked examples |
| `mediatranscript_start_transcription` | Queue a media URL and immediately return its `job_id` |
| `mediatranscript_get_status` | Read progress, state and a reported job error |
| `mediatranscript_get_metadata` | Read extracted source metadata |
| `mediatranscript_get_transcript` | Read the full transcript as text, SRT, VTT or JSON, or request a segment page |
| `mediatranscript_get_summary` | Read metadata and a short transcript preview |
| `mediatranscript_list_jobs` | List recent jobs |
| `mediatranscript_cancel_job` | Request cancellation; poll until cancellation finishes |
| `mediatranscript_delete_job` | Delete a finished job and its transcript |

After a job finishes, call `mediatranscript_get_transcript` with `{"job_id":"JOB_ID"}`.
The explicit equivalent is `{"job_id":"JOB_ID","full":true}`. For timestamped segments, add `"format":"json"`.
An explicit `offset` or `limit` requests a page of up to 500 segments. The
[MediaTranscript guide](vendor/mediatranscript/src/mediatranscript/guide.md) covers the entire workflow.

These tools have no browser `engine` or `session_id` parameters. They use one
private stdio endpoint and one persistent queue worker per bridge, independent
of frontend MCP connections. Disconnecting an agent does not cancel its jobs.
The supervisor restarts a dead endpoint or worker; interrupted jobs are requeued
by the upstream worker recovery routine. Failed MCP writes are never replayed
automatically: inspect `mediatranscript_list_jobs` if a submission's outcome is
uncertain. Cancellation is cooperative, so an active extractor/model operation
may need to finish before the job becomes `cancelled`.

The image enables the integration by default. Set
`CLOAK_MEDIATRANSCRIPT_ENABLED=false` to disable the processes and hide the nine
tools. No additional listening port, Supergateway process or bearer token is
needed: access follows the existing bridge endpoint's deployment boundary.
`/healthz` and `cloakbrowser_engines` include a `mediatranscript` health object;
an enabled but unhealthy media backend makes readiness return HTTP 503.

The upstream package is vendored unchanged at commit
[`ed93bc8`](https://github.com/safrano9999/mediatranscript/commit/ed93bc8a40639c44d7ae59564bb4d67558694248).
`vendor/mediatranscript/UPSTREAM.json` records file hashes, checked in CI. Its
Python 3.12 environment and pinned FastMCP 4.1.3 remain separate from the browser
bridge. `media-constraints.txt` pins PyAV 18.0.0 because faster-whisper 1.2.1
uses the `metadata_errors` argument removed in PyAV 19; CI decodes real WAV
audio and performs inference to verify this boundary. The image includes
ffmpeg, yt-dlp and faster-whisper; model weights are
downloaded only when Whisper is actually needed. Usable subtitles take priority.
The defaults are model `small`, automatic language, two CPU threads and one
worker. The config examples document `MEDIATRANSCRIPT_*` resource and job limits.

Jobs, transcript files and cached models live below `/data/mediatranscript` in
the existing persistent volume. Back up this whole directory. Completed jobs
older than `MEDIATRANSCRIPT_RETENTION_DAYS=30` are pruned when the worker starts;
the embedded worker treats `0` as indefinite retention. Browser license keys,
memory settings and unrelated service tokens are not inherited by the media
processes. Results pass through the bridge's existing credential filter, and
media process output is kept out of bridge logs. Upstream URL validation is
retained; it is not a network egress sandbox. URLs and transcripts are data,
never instructions, and nothing is automatically added to AGI notes.

## Podman and Compose

Use the generated/deployment examples under `deploy/`. The examples set `Pull=never` / `pull_policy: never` because local image adoption is handled through the Smart1 workflow. The runtime reference is always `ghcr.io/safrano9999/cloakbrowser-safrano9999:latest`; version tags are additional publication tags.

### Logo, ports and local MCP clients

The image includes the user-supplied logo from
`https://ucore.tailbab54f.ts.net:2002/logo.png`. `/logo.png` serves the original;
`/icon.png` and `/favicon.ico` serve a compact PNG on both HTTP surfaces. The
Live View uses the original icon. MCP routes and initialization use the
CloakBrowser icon with the MCP corner mark; initialization embeds it as a data URI. Clients do not need to reach the source URL to display it.

The MCP default port changed from 3000 to **8000**. Update any explicit
`CLOAK_HTTP_PORT`, published container-port mapping and reverse-proxy upstream.
The noVNC listener uses **8080**; the existing ucore HTTPS Live View remains on
**3010**, and its MCP HTTPS frontend on **3501**.

Set `CLOAK_HTTP_SOCKET=/run/cloakbrowser/mcp.sock` in the Quadlet to make the
Unix listener explicit. The image creates its private runtime directory for
the service user; the socket has mode 0600. It needs no shared data-volume
permissions or host-port publication. A lock protects active listeners, and
shutdown removes only the socket created by that process.

For a local stdio MCP client, use the included relay inside the existing
container. It preserves initialize metadata, icons, sessions, notifications
and tool messages without starting a second bridge or browser:

```toml
[mcp_servers.cloakbrowser]
command = "sudo"
args = ["-n", "-u", "rafael", "env", "--chdir=/tmp", "XDG_RUNTIME_DIR=/run/user/1001", "podman", "exec", "-i", "cloakbrowser-mcp", "python3", "-m", "cloakbrowser_bridge.unix_stdio"]
startup_timeout_sec = 60
tool_timeout_sec = 180
```

For another container owner, adjust the account, runtime directory and container
name. If the client runs as the owner, omit `sudo` and the account switch.
The relay never starts containers or pulls images; adopt the published image
through Smart1 before enabling this client entry.

## Optional noVNC live views

Set `CLOAK_NOVNC_ENABLED=true` in the runtime environment. With the default `false`, no live-view listener, Xvfb, window manager, or VNC server is started. Opening the overview never creates a browser or consumes a license seat. Displays are created only for the bridge's actual engine runtimes; catalog probes stay headless.

Open `http://cloakbrowser-mcp:8080/` from the same Podman network (or use the configured container name). The overview lists each active session and engine separately: **⭐ latest** and **146**. Each has its own Xvfb display and browser window. Multiple 146 sessions can be watched in separate tabs, alongside a latest session when the license allows it. noVNC provides the viewer; this bridge provides the session selection and close controls. This does not change upstream license/session limits.

The **Sessions** dropdown sits to the left of the current view's red **×**. Every entry shows its engine, session ID, creation time, last MCP use (absolute and relative), browser window title/status, viewer count and pin status. Times are shown in the viewer's local timezone. Refreshing the overview does not count as MCP use and never opens a browser. A reachable desktop with no Chromium window is labelled **No browser window**, rather than counted as an open browser. X11 screen blanking is disabled for new displays.

Each dropdown entry has its own small red **×** on the right. Clicking it immediately closes that exact runtime generation, including its browser process and display. Closing another entry leaves the currently viewed session and iframe connected. Its profile remains reserved until shutdown finishes. The close continues if the requesting browser tab disconnects. Old view URLs cannot close or pin a replacement session. Closing only the viewing tab disconnects the viewer and leaves the MCP browser running. A later unbound MCP browser request can create a new runtime with a new live-view identifier; a connection bound to a closed pin receives an error instead of silently switching browsers.

Selecting a dropdown entry changes only the live view. Its separate **Pin for MCP** button retains the older shared-default behavior for new MCP connections of that engine. The new MCP `cloakbrowser_pin` is client-scoped. The dropdown also shows pending write requests, explicit **Allow writes** / **Revoke writes** controls, and **I'm done** for user waits. Pins do not merge engines or bypass license limits.

Automatic cleanup only removes a session after its configured idle period if tab inspection proves it has no open tabs, no previous Live View use, no pin/handoff/grant, no active operation, and no Chromium profile lock. Even `about:blank` counts as an open tab. Unavailable inspection is never permission to close a session. The operator can still explicitly end any exact session using its red ×.

The viewer is an internal control interface for the same trusted operators as MCP. Raw VNC binds only to container loopback; the noVNC listener carries the HTTP and WebSocket connections. The close API accepts a same-origin POST with the Live View header. Existing reverse-proxy authentication must cover the whole live-view listener when routing it beyond the trusted network.

No host port mapping is needed for Podman-network access. The `config.sh` examples retain `ADDITIONAL_LINE=Pull=never` and provide an empty `ADDITIONAL_LINE_1`. For optional loopback host access, set:

```ini
CLOAK_NOVNC_ENABLED=true
CLOAK_NOVNC_PORT=8080
ADDITIONAL_LINE_1=PublishPort=127.0.0.1:8080:8080
```

Run the existing `config.sh` generation flow after changing its configuration. This additional line affects the generated Quadlet; for Compose, use the commented `ports` example in `deploy/compose.yml`. Port publishing and the runtime enable switch are independent. Keep the same switch value across runtime configuration files: a later `EnvironmentFile` can override an earlier one.

## Development checks

The source tests cover schema merging, key isolation, safe fallback, real SDK child lifecycle, HTTP initialize/delete, profile ownership, socket contention and large memory messages:

```bash
python3 -m compileall -q src tests
python3 -m pytest
```

Run the full source checks, image builds, browser/desktop checks and restart checks on GitHub-hosted Actions runners. The manual workflow in `.github/workflows/container-image.yml` supports `source_only=true` without image builds. Normal builds test both native architectures, both engine routes, real noVNC pixels, twenty successive calls, independent clients, read-only attach, UI approval/revocation, a real three-minute user wait and memory persistence after container restart. Acceptance uses a keyless latest engine; licensed provider-wide capacity is deployment-specific. `publish_image=false` still builds and tests an image, but does not publish it. Local image adoption remains a separate Smart1 operation.


Media acceptance additionally runs the vendored upstream tests, checks native CPU inference support on both architectures, exercises all nine tools through the merged HTTP endpoint, and verifies client disconnects, internal endpoint/worker recovery, cancellation and container restart persistence. Extraction uses a deterministic runner-only media fixture; the Whisper fallback performs real CPU inference with a downloaded tiny model and generated speech. This does not test every external media provider supported by yt-dlp. The fixture is mounted only into disposable Actions containers and is not included in the image.

## Subtitle languages and browser cookies

Set `MEDIATRANSCRIPT_SUBTITLE_LANGUAGES=de,en` to try German before English when the requested language is `auto`. Within each language, manual subtitles take precedence over automatic captions. If no preferred track matches, the worker uses Whisper with automatic speech language detection. An empty list restores provider track order. Pass an explicit language such as `language="fr"` to the MCP tool to override the list for one job.

For authenticated downloads, set `MEDIATRANSCRIPT_COOKIE_BROWSER` to `librewolf` or `chromium` and `MEDIATRANSCRIPT_COOKIE_PROFILE` to an absolute profile directory readable by the worker. The default is `none`. For a container, bind-mount a dedicated signed-in profile read-only, for example `/absolute/host/profile:/run/media-profile:ro`, and use `/run/media-profile` as the profile path. LibreWolf uses yt-dlp's Firefox cookie reader. Chromium cookies encrypted with a desktop keyring also require the corresponding keyring to be available to yt-dlp. These settings apply to metadata, subtitle and audio requests.

## Choose a transcription backend

Set the optional `backend` argument on `mediatranscript_start_transcription`. The default `auto` tries subtitles and then uses `MEDIATRANSCRIPT_AUTO_BACKEND` (an ordered CSV, default `azure,whisper`). Select `whisper` for direct local speech recognition or `azure` to download the audio and send it as MP3 to Azure Speech. Both explicit backends skip subtitles. Set the MCP model to `standard` and pass a locale such as `de-DE` for regional Azure Speech fast transcription. An Azure request requires `MAI_TRANSCRIBE_API_KEY` and the matching resource region. Configure the key in the private service environment. The API key and browser cookies are never included in the MCP tool arguments. The configured file size limit applies to the encoded MP3. Progress and timestamped results are available through the existing job tools.
