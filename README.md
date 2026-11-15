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

The bridge adds an optional `engine` value (`latest` or `146`) to every upstream tool. The argument is removed before forwarding. If it is omitted, the current MCP session engine is reused, then `CLOAK_DEFAULT_ENGINE` is used for a new session. Child processes and profiles are created lazily per frontend MCP session; they are not globally shared between users.

The tools `cloakbrowser_engines`, `cloakbrowser_guide`, and `cloakbrowser_release` expose local status, the operating rule, and a targeted release operation. The bridge keeps upstream `cloakbrowser_binary_info` and `cloakbrowser_bridge_info` in the merged catalog.

The same public `/mcp` endpoint also contains the four tools from the private [`claude-memory-mcp`](https://github.com/safrano9999/claude-memory-mcp) repository: `AGI_add_note`, `AGI_read_notes`, `AGI_search_notes`, and `AGI_delete_note`. In the image, the small socket adapter is vendored into the package so the GitHub Actions build does not need a second checkout or a public dependency. The bridge starts it lazily as an internal child process and talks to it through `/data/claude-memory/memory.sock`; there is no second network listener. The SQLite file remains inspectable and user-owned under `/data/claude-memory/memory.sqlite3`.

## Occupied latest session rule

When `latest` is occupied, has a busy profile, or reports a license/session-capacity error, the bridge reports the observed condition and asks whether the identified blocking session should be released. It leaves that session and profile untouched while waiting. Independent work continues immediately on `146` with a separate usable profile. The assistant using the MCP presents that question to the user; the bridge does not infer approval from silence, elapsed time, or a successful fallback.

`CLOAK_AUTO_FALLBACK=true` enables fallback only when the latest child fails before a tool call is sent and the failure is positively identified as a capacity or launch blockage. The bridge never blindly repeats a possibly completed click, submission, or other side effect on another engine. `cloakbrowser_release` requires the exact bridge-owned session id and `confirm=true`; it cannot forcibly clear a provider-side seat or an unregistered stale lock.

Every fallback returns the blockage, actual engine and release question in both text and `_meta.cloakbrowser`. A capacity error after dispatch is returned as an error without replaying the operation; the next independent call can use 146 with a separate profile. Explicit `engine` selection is respected. Closing a session waits for its in-flight operation before releasing its profile reservation. Each internal SDK connection owns a dedicated task throughout startup and shutdown.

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

Initialize metadata is retained for subsequent requests. Profile reservations belong to a `(session, engine)` pair: switching engines while the same configured profile is still in use is rejected. A successful MCP HTTP `DELETE` closes that session's child processes and releases its reservations.

The legacy archives are pinned in `Containerfile` to CloakBrowser Chromium `146.0.7680.177.5` on Linux x86_64 and `146.0.7680.177.3` on Linux arm64, with the release SHA-256 values recorded in the `ADD --checksum` lines. The current CloakBrowser MCP wrapper's compatibility with a keyless custom v146 executable must still be verified by the later GitHub Actions smoke run; the code keeps `CLOAK_LEGACY_COMMAND` configurable for a compatible legacy wrapper if required.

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
| `CLOAK_SESSION_IDLE_SECONDS` | `3600` | Local idle cleanup; `0` disables it |
| `AGI_MEMORY_SOCKET` | `/data/claude-memory/memory.sock` | Internal Unix socket for the four AGI tools |
| `AGI_MEMORY_DB` | `/data/claude-memory/memory.sqlite3` | Persistent, inspectable SQLite note store |

The endpoint remains one listener. Do not expose separate latest/146 ports.

`GET /healthz` checks the HTTP bridge event loop on the same listener and replaces the base image's launcher-specific healthcheck. It does not launch a browser. The runner smoke check negotiates MCP, accepts the empty notification acknowledgement and reads SSE responses without waiting for the stream to close.

The memory socket uses an advisory ownership lock plus an active-listener check. A second process cannot replace the running service, and shutdown removes only the socket inode owned by that process. Requests and responses support frames up to 64 MiB; larger results return an explicit error requesting a smaller page. Socket errors never cause automatic replay of writes.

The socket service is mirrored from `safrano9999/claude-memory-mcp` commit `ae046eb`; keep `src/claude_memory_mcp/socket_server.py` identical in both repositories when updating it.

## Podman and Compose

Use the generated/deployment examples under `deploy/`. The examples set `Pull=never` / `pull_policy: never` because local image adoption is handled through the Smart1 workflow. The runtime reference is always `ghcr.io/safrano9999/cloakbrowser-safrano9999:latest`; version tags are additional publication tags.

## Development checks

The source tests cover schema merging, key isolation, safe fallback, real SDK child lifecycle, HTTP initialize/delete, profile ownership, socket contention and large memory messages:

```bash
python3 -m compileall -q src tests
python3 -m pytest
```

These checks do not start a browser or build an image. Image builds and container smoke tests are deliberately confined to the manual GitHub Actions workflow in `.github/workflows/container-image.yml`.

