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

The bridge adds optional `engine` (`latest` or `146`) and `browser_session_id` arguments to every upstream tool and removes them before forwarding. `browser_session_id` resumes an existing browser across MCP reconnects; obtain it from `cloakbrowser_engines` or `_meta.cloakbrowser.browser_session_id` in a tool result. Unknown or closed targets fail without creating a replacement. Without a selector, the connection keeps its own browser, or uses an explicitly pinned session for its engine, or lazily creates a separate runtime and profile. An initialize profile assignment takes precedence over a shared pin.

The tools `cloakbrowser_engines`, `cloakbrowser_guide`, `cloakbrowser_select_session`, and `cloakbrowser_release` expose local status, the operating rule, pinning, and targeted release. `cloakbrowser_select_session(session_id, engine, pin=true)` sets the shared default for new MCP connections using that engine. Existing connections retain their browser even if the pin changes. `pin=false` removes that default. For one call only, pass `browser_session_id` on the browser tool instead. Pins prevent idle cleanup but cannot survive a service restart or explicit close. The bridge keeps upstream `cloakbrowser_binary_info` and `cloakbrowser_bridge_info` in the merged catalog.

The same public `/mcp` endpoint also contains the four tools from the private [`claude-memory-mcp`](https://github.com/safrano9999/claude-memory-mcp) repository: `AGI_add_note`, `AGI_read_notes`, `AGI_search_notes`, and `AGI_delete_note`. In the image, the small socket adapter is vendored into the package so the GitHub Actions build does not need a second checkout or a public dependency. The bridge starts it lazily as an internal child process and talks to it through `/data/claude-memory/memory.sock`; there is no second network listener. The SQLite file remains inspectable and user-owned under `/data/claude-memory/memory.sqlite3`.

## Occupied latest session rule

When `latest` is occupied, has a busy profile, or reports a license/session-capacity error, the bridge reports the observed condition and asks whether the identified blocking session should be released. It leaves that session and profile untouched while waiting. Independent work continues immediately on `146` with a separate usable profile. The assistant using the MCP presents that question to the user; the bridge does not infer approval from silence, elapsed time, or a successful fallback.

`CLOAK_AUTO_FALLBACK=true` enables fallback only when the latest child fails before a tool call is sent and the failure is positively identified as a capacity or launch blockage. The bridge never blindly repeats a possibly completed click, submission, or other side effect on another engine. `cloakbrowser_release` requires the exact bridge-owned session id and `confirm=true`; it cannot forcibly clear a provider-side seat or an unregistered stale lock.

Every fallback returns the blockage, actual engine and release question in both text and `_meta.cloakbrowser`. A capacity error after dispatch is returned as an error without replaying the operation; the next independent call can use 146 with a separate profile. Explicit `engine` selection is respected. A normal MCP `DELETE` detaches the transport but leaves the browser runtime and profile reservation alive, so a client disconnect cannot erase a visible browser tab. The idle janitor still cleans up abandoned sessions; set `CLOAK_RELEASE_ON_MCP_DELETE=true` only when transport deletion should close browsers immediately. The explicitly confirmed noVNC close can interrupt the selected runtime's in-flight operation; that operation is never replayed. Each internal SDK connection owns a dedicated task throughout startup and shutdown.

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

The same profile must never be opened concurrently or reused automatically by the legacy engine. A fallback receives a separate profile. The latest child receives `CLOAKBROWSER_LICENSE_KEY`; the legacy environment explicitly removes that variable and uses the pinned executable at `/opt/cloakbrowser-146/cloakbrowser`.

Initialize metadata is retained for subsequent requests. Profile reservations belong to a `(session, engine)` pair: switching engines while the same configured profile is still in use is rejected. A successful MCP HTTP `DELETE` normally detaches only the transport; explicit release, the noVNC close control, idle cleanup, or service shutdown closes the child processes and releases reservations.

The legacy archives are pinned in `Containerfile` to CloakBrowser Chromium `146.0.7680.177.5` on Linux x86_64 and `146.0.7680.177.3` on Linux arm64, with the release SHA-256 values recorded in the `ADD --checksum` lines. GitHub Actions verifies the wrapper with the keyless v146 executable on both architectures; `CLOAK_LEGACY_COMMAND` remains configurable.

This project is MIT-licensed. CloakBrowser wrapper code and compiled binaries remain subject to their upstream terms; the binary terms prohibit redistributing it as a general OEM/SaaS service without the required license. Keep the GHCR package private.

## Configuration

`env.example`, `config.conf_example`, and `container.example` follow the existing CITADEL/config.sh conventions. Important values are:

| Variable | Default | Purpose |
| --- | --- | --- |
| `CLOAKBROWSER_LICENSE_KEY` | unset | Latest-engine key; never passed to 146 |
| `CLOAK_DEFAULT_ENGINE` | `latest` | Engine for a new session |
| `CLOAK_AUTO_FALLBACK` | `true` | Capacity fallback to 146 before a call is sent |
| `CLOAK_HTTP_PORT` | `3000` | Internal MCP listener |
| `CLOAK_LATEST_COMMAND` | current bridge CLI | Latest child command |
| `CLOAK_LEGACY_COMMAND` | current bridge CLI | Legacy child command override |
| `CLOAK_LATEST_PROFILE_ROOT` | `/data/profiles/latest` | Generated latest profiles |
| `CLOAK_LEGACY_PROFILE_ROOT` | `/data/profiles/146` | Generated legacy profiles |
| `CLOAK_SESSION_IDLE_SECONDS` | `3600` | Idle cleanup of unpinned sessions without live viewers; `0` disables it |
| `CLOAK_RELEASE_ON_MCP_DELETE` | `false` | Close browser runtimes when the MCP transport sends `DELETE` |
| `CLOAK_NOVNC_ENABLED` | `false` | Optional live-view overview and one display per session/engine |
| `CLOAK_NOVNC_HOST` | `0.0.0.0` | Bind inside the container network |
| `CLOAK_NOVNC_PORT` | `6080` | Single HTTP/WebSocket port for all live views |
| `CLOAK_NOVNC_RESOLUTION` | `1440x900` | Virtual display size, up to 4096×2160 |
| `AGI_MEMORY_SOCKET` | `/data/claude-memory/memory.sock` | Internal Unix socket for the four AGI tools |
| `AGI_MEMORY_DB` | `/data/claude-memory/memory.sqlite3` | Persistent, inspectable SQLite note store |

MCP remains one listener. The optional noVNC listener uses one additional port for all engines and sessions.

`GET /healthz` checks the HTTP bridge event loop on the same listener and replaces the base image's launcher-specific healthcheck. It does not launch a browser. The runner smoke check negotiates MCP, accepts the empty notification acknowledgement and reads SSE responses without waiting for the stream to close.

The memory socket uses an advisory ownership lock plus an active-listener check. A second process cannot replace the running service, and shutdown removes only the socket inode owned by that process. Requests and responses support frames up to 64 MiB; larger results return an explicit error requesting a smaller page. Socket errors never cause automatic replay of writes.

The socket service is mirrored from `safrano9999/claude-memory-mcp` commit `ae046eb`; keep `src/claude_memory_mcp/socket_server.py` identical in both repositories when updating it.

## Podman and Compose

Use the generated/deployment examples under `deploy/`. The examples set `Pull=never` / `pull_policy: never` because local image adoption is handled through the Smart1 workflow. The runtime reference is always `ghcr.io/safrano9999/cloakbrowser-safrano9999:latest`; version tags are additional publication tags.

## Optional noVNC live views

Set `CLOAK_NOVNC_ENABLED=true` in the runtime environment. With the default `false`, no live-view listener, Xvfb, window manager, or VNC server is started. Opening the overview never creates a browser or consumes a license seat. Displays are created only for the bridge's actual engine runtimes; catalog probes stay headless.

Open `http://cloakbrowser-mcp:6080/` from the same Podman network (or use the configured container name). The overview lists each active session and engine separately: **⭐ latest** and **146**. Each has its own Xvfb display and browser window. Multiple 146 sessions can be watched in separate tabs, alongside a latest session when the license allows it. noVNC provides the viewer; this bridge provides the session selection and close controls. This does not change upstream license/session limits.

The **Sessions** dropdown sits to the left of the current view's red **×**. Every entry shows its engine, session ID, creation time, last MCP use (absolute and relative), browser window title/status, viewer count and pin status. Times are shown in the viewer's local timezone. Refreshing the overview does not count as MCP use and never opens a browser. A reachable desktop with no Chromium window is labelled **No browser window**, rather than counted as an open browser. X11 screen blanking is disabled for new displays.

Each dropdown entry has its own small red **×** on the right. Confirming closes only that exact runtime generation, including its browser process and display. Closing another entry leaves the currently viewed session and iframe connected. Its profile remains reserved until shutdown finishes. The close continues if the requesting browser tab disconnects. Old view URLs cannot close or pin a replacement session. Closing only the viewing tab disconnects the viewer and leaves the MCP browser running. A later unbound MCP browser request can create a new runtime with a new live-view identifier; a connection bound to a closed pin receives an error instead of silently switching browsers.

Selecting a dropdown entry changes only the live view. Its separate **Pin for MCP** button explicitly changes the shared default for new MCP connections of that engine and protects the session from idle cleanup. A connected live viewer also prevents idle cleanup while it remains connected. Pins do not merge engines or bypass license limits. Browser tools can still explicitly close windows and tabs; a pin is not protection against an explicit close operation.

The viewer is an internal control interface for the same trusted operators as MCP. Raw VNC binds only to container loopback; the noVNC listener carries the HTTP and WebSocket connections. The close API requires an explicit same-origin confirmation. Existing reverse-proxy authentication must cover the whole live-view listener when routing it beyond the trusted network.

No host port mapping is needed for Podman-network access. The `config.sh` examples retain `ADDITIONAL_LINE=Pull=never` and provide an empty `ADDITIONAL_LINE_1`. For optional loopback host access, set:

```ini
CLOAK_NOVNC_ENABLED=true
CLOAK_NOVNC_PORT=6080
ADDITIONAL_LINE_1=PublishPort=127.0.0.1:6080:6080
```

Run the existing `config.sh` generation flow after changing its configuration. This additional line affects the generated Quadlet; for Compose, use the commented `ports` example in `deploy/compose.yml`. Port publishing and the runtime enable switch are independent. Keep the same switch value across runtime configuration files: a later `EnvironmentFile` can override an earlier one.

## Development checks

The source tests cover schema merging, key isolation, safe fallback, real SDK child lifecycle, HTTP initialize/delete, profile ownership, socket contention and large memory messages:

```bash
python3 -m compileall -q src tests
python3 -m pytest
```

Run the full source checks, image builds, browser/desktop checks and restart checks on GitHub-hosted Actions runners. The manual workflow in `.github/workflows/container-image.yml` supports `source_only=true` for regression and real-browser UI checks without building an image. The normal build tests both native architectures with live view off and on, including streamed browser pixels, dropdown closure of another session, reconnect/pin reuse, stale links and display cleanup. `publish_image=false` still builds and tests an image, but does not publish it. Local image adoption remains a separate Smart1 operation.

