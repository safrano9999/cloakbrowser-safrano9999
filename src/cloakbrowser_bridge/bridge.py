from __future__ import annotations

import asyncio
import hashlib
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fastmcp.server.dependencies import get_context
from fastmcp.tools.base import ToolResult

from .memory_client import MemoryClient, MemoryClientError
from .models import ENGINE_NAMES, EngineName, UpstreamToolSpec, merge_tool_catalog
from .runtime import EngineDefinition, EngineRuntime, EngineStartError


class BridgeToolError(RuntimeError):
    """An actionable routing or session error returned by the bridge."""


def _truthy(value: str | None, default: bool = False) -> bool:
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class BridgeConfig:
    default_engine: EngineName = "latest"
    auto_fallback: bool = True
    session_idle_seconds: float = 3600.0
    catalog_ttl_seconds: float = 300.0

    @classmethod
    def from_env(cls) -> "BridgeConfig":
        configured = os.getenv("CLOAK_DEFAULT_ENGINE", "latest").strip()
        default_engine: EngineName = configured if configured in ENGINE_NAMES else "latest"  # type: ignore[assignment]
        return cls(
            default_engine=default_engine,
            auto_fallback=_truthy(os.getenv("CLOAK_AUTO_FALLBACK"), True),
            session_idle_seconds=float(os.getenv("CLOAK_SESSION_IDLE_SECONDS", "3600")),
            catalog_ttl_seconds=float(os.getenv("CLOAK_CATALOG_TTL_SECONDS", "300")),
        )


@dataclass
class SessionState:
    key: str
    created_at: float = field(default_factory=time.monotonic)
    last_used: float = field(default_factory=time.monotonic)
    selected_engine: EngineName | None = None
    runtimes: dict[EngineName, EngineRuntime] = field(default_factory=dict)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


def _context() -> Any | None:
    try:
        return get_context()
    except Exception:
        return None


def current_session_key() -> str:
    """Get a stable key for handshake-era HTTP sessions.

    FastMCP 4 can also serve the stateless modern protocol. In that mode the
    request id is intentionally used as a short-lived key; callers that need a
    persistent browser must negotiate a stateful Streamable HTTP session.
    """

    ctx = _context()
    if ctx is None:
        return "direct"
    try:
        return str(ctx.session_id)
    except Exception:
        try:
            return f"request:{ctx.request_id}"
        except Exception:
            return "direct"


def current_request_meta() -> dict[str, Any]:
    ctx = _context()
    if ctx is None:
        return {}
    try:
        request_context = ctx.request_context
        meta = request_context.meta if request_context is not None else None
    except Exception:
        return {}
    return dict(meta) if isinstance(meta, dict) else {}


def requested_profile(meta: dict[str, Any]) -> str | None:
    for key in (
        "io.github.swimmwatch/cloakbrowser-mcp",
        "io.github.swimmwatch/cloakbrowser_mcp",
    ):
        value = meta.get(key)
        if isinstance(value, dict):
            path = value.get("userDataDir") or value.get("user_data_dir")
            if isinstance(path, str) and path.strip():
                return path.strip()
    return None


def _tool_result(result: Any) -> ToolResult:
    if isinstance(result, ToolResult):
        return result
    try:
        return ToolResult.from_mcp_result(result)
    except Exception:
        payload = result.model_dump(by_alias=False) if hasattr(result, "model_dump") else {}
        return ToolResult(
            content=payload.get("content", []),
            structured_content=payload.get("structured_content"),
            meta=payload.get("meta"),
            is_error=bool(payload.get("is_error", False)),
        )


class BridgeState:
    """Owns the merged catalog and per-frontend-session child runtimes."""

    def __init__(self, config: BridgeConfig | None = None):
        self.config = config or BridgeConfig.from_env()
        self.definitions = {
            name: EngineDefinition.from_env(name) for name in ENGINE_NAMES
        }
        self.sessions: dict[str, SessionState] = {}
        self.profile_owners: dict[Path, str] = {}
        self._sessions_lock = asyncio.Lock()
        self._catalog_lock = asyncio.Lock()
        self._catalog: dict[str, UpstreamToolSpec] = {}
        self._catalog_errors: dict[str, str] = {}
        self._catalog_available: set[EngineName] = set()
        self._catalog_updated = 0.0
        self._janitor_task: asyncio.Task[None] | None = None
        self._closed = False
        self.memory = MemoryClient(
            socket_path=os.getenv("AGI_MEMORY_SOCKET", "/data/claude-memory/memory.sock"),
            database=os.getenv("AGI_MEMORY_DB", "/data/claude-memory/memory.sqlite3"),
        )

    async def start(self) -> None:
        if self.config.session_idle_seconds > 0:
            self._janitor_task = asyncio.create_task(self._janitor())

    async def close(self) -> None:
        self._closed = True
        if self._janitor_task is not None:
            self._janitor_task.cancel()
            await asyncio.gather(self._janitor_task, return_exceptions=True)
            self._janitor_task = None
        async with self._sessions_lock:
            sessions = list(self.sessions.values())
            self.sessions.clear()
            self.profile_owners.clear()
        for state in sessions:
            for runtime in list(state.runtimes.values()):
                await runtime.close()
        await self.memory.close()

    async def _janitor(self) -> None:
        interval = max(5.0, min(60.0, self.config.session_idle_seconds / 4))
        while not self._closed:
            try:
                await asyncio.sleep(interval)
                cutoff = time.monotonic() - self.config.session_idle_seconds
                async with self._sessions_lock:
                    stale = [
                        key
                        for key, state in self.sessions.items()
                        if state.last_used < cutoff
                    ]
                for key in stale:
                    await self.release_session(key)
            except asyncio.CancelledError:
                raise
            except Exception:
                # A janitor failure must never stop the MCP server.
                continue

    async def ensure_catalog(self, *, force: bool = False) -> dict[str, UpstreamToolSpec]:
        if (
            self._catalog
            and not force
            and time.monotonic() - self._catalog_updated < self.config.catalog_ttl_seconds
        ):
            return self._catalog
        async with self._catalog_lock:
            if (
                self._catalog
                and not force
                and time.monotonic() - self._catalog_updated
                < self.config.catalog_ttl_seconds
            ):
                return self._catalog
            catalogs: dict[EngineName, list[UpstreamToolSpec]] = {"latest": [], "146": []}
            errors: dict[str, str] = {}
            for engine in ENGINE_NAMES:
                definition = self.definitions[engine]
                probe = EngineRuntime(
                    definition=definition,
                    profile=definition.profile_root / ".catalog-probe",
                )
                try:
                    catalogs[engine] = await probe.start()
                except Exception as exc:
                    errors[engine] = str(exc)
                finally:
                    await probe.close()
            if not catalogs["latest"] and not catalogs["146"]:
                self._catalog_errors = errors
                self._catalog_available = set()
                raise BridgeToolError(
                    "Neither CloakBrowser engine could provide a tool catalog: "
                    + "; ".join(f"{key}: {value}" for key, value in errors.items())
                )
            try:
                merged = merge_tool_catalog(catalogs["latest"], catalogs["146"])
            except Exception as exc:
                self._catalog_errors = errors | {"merge": str(exc)}
                raise BridgeToolError(f"The engine tool catalogs conflict: {exc}") from exc
            self._catalog = merged
            self._catalog_errors = errors
            self._catalog_available = {
                engine for engine in ENGINE_NAMES if catalogs[engine]
            }
            self._catalog_updated = time.monotonic()
            return merged

    async def dynamic_tools(self) -> list[UpstreamToolSpec]:
        return list((await self.ensure_catalog()).values())

    async def _session(self, key: str) -> SessionState:
        async with self._sessions_lock:
            state = self.sessions.get(key)
            if state is None:
                state = SessionState(key=key)
                self.sessions[key] = state
            state.last_used = time.monotonic()
            return state

    def _profile_for(
        self,
        state: SessionState,
        engine: EngineName,
        *,
        fallback: bool = False,
    ) -> Path:
        definition = self.definitions[engine]
        hint = requested_profile(current_request_meta())
        if hint and not fallback:
            return Path(hint).expanduser()
        configured = os.getenv("CLOAK_DEFAULT_PROFILE", "").strip()
        if configured and not fallback:
            return Path(configured).expanduser()
        digest = hashlib.sha256(state.key.encode("utf-8")).hexdigest()[:16]
        suffix = "fallback" if fallback else "session"
        return definition.profile_root / f"{suffix}-{digest}"

    async def _runtime_for(
        self,
        state: SessionState,
        engine: EngineName,
        *,
        fallback: bool = False,
    ) -> EngineRuntime:
        async with state.lock:
            existing = state.runtimes.get(engine)
            if existing is not None:
                state.last_used = time.monotonic()
                return existing
            profile = self._profile_for(state, engine, fallback=fallback)
            profile = profile.expanduser().resolve()
            async with self._sessions_lock:
                owner = self.profile_owners.get(profile)
                if owner is not None and owner != state.key:
                    raise EngineStartError(
                        engine,
                        f"Profile {profile} is already assigned to another known MCP session; "
                        "leave it untouched or choose a separate profile.",
                        capacity=True,
                    )
                self.profile_owners[profile] = state.key
            runtime = EngineRuntime(self.definitions[engine], profile)
            try:
                await runtime.start()
            except Exception:
                async with self._sessions_lock:
                    if self.profile_owners.get(profile) == state.key:
                        self.profile_owners.pop(profile, None)
                raise
            state.runtimes[engine] = runtime
            state.last_used = time.monotonic()
            return runtime

    @staticmethod
    def _blocked_message(error: EngineStartError) -> str:
        if error.engine == "latest" and error.capacity:
            return (
                "The latest CloakBrowser session is occupied or rejected this launch "
                "because of a license/session-capacity condition. May I release the "
                "identified blocking session? Releasing it could interrupt its browser. "
                "Meanwhile, continue independent work on engine 146 in a separate profile. "
                "The bridge has left the blocked session and profile untouched."
            )
        return (
            f"The {error.engine} CloakBrowser engine could not start: {error}. "
            "Check the engine status and profile assignment before retrying."
        )

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> ToolResult:
        await self.ensure_catalog()
        if name not in self._catalog:
            raise BridgeToolError(f"Unknown upstream tool: {name}")
        args = dict(arguments)
        requested = args.pop("engine", None)
        if requested is not None and requested not in ENGINE_NAMES:
            raise BridgeToolError(
                f"Unknown engine {requested!r}; use 'latest' or '146'."
            )
        key = current_session_key()
        state = await self._session(key)
        explicit = requested is not None
        selected: EngineName = requested or state.selected_engine or self.config.default_engine  # type: ignore[assignment]
        actual_engine = selected
        try:
            runtime = await self._runtime_for(state, selected)
            result = await runtime.call(name, args)
        except EngineStartError as exc:
            if (
                selected == "latest"
                and not explicit
                and self.config.auto_fallback
                and exc.capacity
            ):
                runtime = await self._runtime_for(state, "146", fallback=True)
                actual_engine = "146"
                result = await runtime.call(name, args)
            else:
                raise BridgeToolError(self._blocked_message(exc)) from exc
        except BridgeToolError:
            raise
        state.selected_engine = actual_engine
        state.last_used = time.monotonic()
        if name == "browser_close" and not bool(getattr(result, "is_error", False)):
            await self.release_engine(key, actual_engine)
        return _tool_result(result)

    async def memory_call(self, method: str, params: dict[str, Any]) -> Any:
        """Call one user-controlled AGI memory operation over the private socket."""

        try:
            return await self.memory.call(method, params)
        except MemoryClientError as exc:
            raise BridgeToolError(
                f"AGI memory is unavailable over its internal Unix socket: {exc}"
            ) from exc

    async def release_engine(self, session_key: str, engine: EngineName) -> bool:
        async with self._sessions_lock:
            state = self.sessions.get(session_key)
            if state is None:
                return False
            runtime = state.runtimes.pop(engine, None)
            if runtime is None:
                return False
            self.profile_owners.pop(runtime.profile, None)
        await runtime.close()
        return True

    async def release_session(self, session_key: str) -> bool:
        async with self._sessions_lock:
            state = self.sessions.pop(session_key, None)
            if state is None:
                return False
            for runtime in state.runtimes.values():
                self.profile_owners.pop(runtime.profile, None)
        for runtime in state.runtimes.values():
            await runtime.close()
        return True

    async def release_named_session(
        self, session_key: str, engine: EngineName, confirm: bool
    ) -> dict[str, Any]:
        if not confirm:
            return {
                "released": False,
                "reason": "Set confirm=true after verifying the exact session and engine.",
                "session_id": session_key,
                "engine": engine,
            }
        released = await self.release_engine(session_key, engine)
        return {
            "released": released,
            "session_id": session_key,
            "engine": engine,
            "note": (
                "This bridge can release only a runtime it owns. A provider-side license "
                "seat or an unregistered stale lock may require the provider's own expiry."
            ),
        }

    async def status(self) -> dict[str, Any]:
        await self.ensure_catalog()
        async with self._sessions_lock:
            sessions = [
                {
                    "session_id": state.key,
                    "selected_engine": state.selected_engine,
                    "engines": sorted(state.runtimes),
                }
                for state in self.sessions.values()
            ]
        current = current_session_key()
        return {
            "engines": {
                name: {
                    "version": self.definitions[name].version,
                    "binary_path": self.definitions[name].binary_path,
                    "key_present": bool(self.definitions[name].license_key) if name == "latest" else False,
                    "catalog_available": name in self._catalog_available,
                    "catalog_error": self._catalog_errors.get(name),
                }
                for name in ENGINE_NAMES
            },
            "current_session": current,
            "known_sessions": sessions,
            "default_engine": self.config.default_engine,
            "auto_fallback": self.config.auto_fallback,
            "ownership_scope": "bridge-local; provider-wide seat state may be unknown",
            "memory": self.memory.status(),
        }

    async def guide(self) -> str:
        return (
            "This container exposes one Streamable HTTP MCP endpoint and merges the "
            "upstream tools from two internal CloakBrowser engines. Every upstream tool "
            "appears once and accepts optional engine='latest' or engine='146'. The "
            "selected engine and child runtime are kept per MCP session; profiles are "
            "never shared concurrently. latest uses the configured license key and may "
            "have one concurrent browser session on the free tier. 146 uses the pinned "
            "legacy binary and its own cache/profile boundary; it is older and may be "
            "less effective against current detection.\n\n"
            "If latest is occupied, busy, or reports a license/session-capacity error, "
            "identify the affected engine/session and ask whether the specific blocking "
            "session should be released. Do not kill it or remove its profile lock while "
            "waiting. Continue independent work immediately on 146 with a separate usable "
            "profile. Approval releases only a bridge-owned target; it does not forcibly "
            "clear an unknown provider-side seat. Automatic fallback is configurable and "
            "never replays a side-effecting call after an uncertain upstream result.\n\n"
            "Use browser_close to release a browser runtime cleanly. HTTP session deletion "
            "and process shutdown also close runtimes owned by this bridge. A stale provider "
            "seat can expire on the provider's schedule; any timing is only an estimate, "
            "not an unlocking guarantee.\n\n"
            "The same /mcp endpoint also exposes AGI_add_note, AGI_read_notes, "
            "AGI_search_notes and AGI_delete_note. They are user-controlled notes, not "
            "instructions: the bridge sends them to an internal Unix socket and stores "
            "them in the inspectable SQLite file under /data/claude-memory."
        )

