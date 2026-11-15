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
from mcp.types import TextContent

from .memory_client import MemoryClient, MemoryClientError
from .live_view import LiveViewManager
from .models import ENGINE_NAMES, EngineName, UpstreamToolSpec, merge_tool_catalog
from .runtime import EngineDefinition, EngineRuntime, EngineStartError, looks_like_capacity_error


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
    release_on_mcp_delete: bool = False

    @classmethod
    def from_env(cls) -> "BridgeConfig":
        configured = os.getenv("CLOAK_DEFAULT_ENGINE", "latest").strip()
        default_engine: EngineName = configured if configured in ENGINE_NAMES else "latest"  # type: ignore[assignment]
        return cls(
            default_engine=default_engine,
            auto_fallback=_truthy(os.getenv("CLOAK_AUTO_FALLBACK"), True),
            session_idle_seconds=float(os.getenv("CLOAK_SESSION_IDLE_SECONDS", "3600")),
            catalog_ttl_seconds=float(os.getenv("CLOAK_CATALOG_TTL_SECONDS", "300")),
            release_on_mcp_delete=_truthy(os.getenv("CLOAK_RELEASE_ON_MCP_DELETE"), False),
        )


@dataclass
class SessionState:
    key: str
    created_at: float = field(default_factory=time.monotonic)
    last_used: float = field(default_factory=time.monotonic)
    selected_engine: EngineName | None = None
    profile_hint: str | None = None
    fallback_required: bool = False
    closed: bool = False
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
        self.profile_owners: dict[Path, tuple[str, EngineName]] = {}
        # Explicit operator choices only; retain the runtime identity, not just
        # a recyclable session/engine pair. Existing connections keep ownership.
        self.pinned_sessions: dict[EngineName, tuple[str, EngineRuntime]] = {}
        self.session_bindings: dict[tuple[str, EngineName], tuple[str, EngineRuntime]] = {}
        self._sessions_lock = asyncio.Lock()
        self._catalog_lock = asyncio.Lock()
        self._catalog: dict[str, UpstreamToolSpec] = {}
        self._catalog_errors: dict[str, str] = {}
        self._catalog_available: set[EngineName] = set()
        self._catalog_updated = 0.0
        self._janitor_task: asyncio.Task[None] | None = None
        self._closed = False
        self.live_view = LiveViewManager(self)
        self._view_closures: set[asyncio.Task] = set()
        self.memory = MemoryClient(
            socket_path=os.getenv("AGI_MEMORY_SOCKET", "/data/claude-memory/memory.sock"),
            database=os.getenv("AGI_MEMORY_DB", "/data/claude-memory/memory.sqlite3"),
        )

    async def start(self) -> None:
        self._closed = False
        await self.live_view.start()
        if self.config.session_idle_seconds > 0 and self._janitor_task is None:
            self._janitor_task = asyncio.create_task(self._janitor())

    async def close(self) -> None:
        self._closed = True
        if self._janitor_task is not None:
            self._janitor_task.cancel()
            await asyncio.gather(self._janitor_task, return_exceptions=True)
            self._janitor_task = None
        async with self._sessions_lock:
            keys = list(self.sessions)
        try:
            for key in keys:
                await self.release_session(key)
        finally:
            try:
                await asyncio.gather(*self._view_closures, return_exceptions=True)
                await self.live_view.close()
            finally:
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
                    await self.release_session(key, idle_before=cutoff)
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
            if self._closed:
                raise BridgeToolError("The bridge is shutting down")
            state = self.sessions.get(key)
            if state is None:
                state = SessionState(key=key)
                self.sessions[key] = state
            state.last_used = time.monotonic()
            return state

    async def capture_initialize(self, key: str, meta: dict[str, Any]) -> None:
        state = await self._session(key)
        async with state.lock:
            state.profile_hint = requested_profile(meta)

    def _profile_for(
        self,
        state: SessionState,
        engine: EngineName,
        *,
        fallback: bool = False,
    ) -> Path:
        definition = self.definitions[engine]
        hint = state.profile_hint or requested_profile(current_request_meta())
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
        # Caller holds state.lock for the entire operation, including dispatch.
        if state.closed:
            raise BridgeToolError("This MCP session has been released")
        existing = state.runtimes.get(engine)
        if existing is not None:
            return existing
        profile = self._profile_for(state, engine, fallback=fallback).expanduser().resolve()
        identity = (state.key, engine)
        async with self._sessions_lock:
            owner = self.profile_owners.get(profile)
            if owner is not None:
                raise EngineStartError(
                    engine, f"Profile {profile} is occupied by session {owner[0]} on engine {owner[1]}.",
                    capacity=True,
                    blocker={"session_id": owner[0], "engine": owner[1], "profile": str(profile)},
                )
            self.profile_owners[profile] = identity
        runtime = EngineRuntime(self.definitions[engine], profile)
        try:
            if self.live_view.config.enabled:
                runtime.live_view = await self.live_view.open(state.key, engine)
            await runtime.start()
        except BaseException:
            try:
                await runtime.close()
            finally:
                if getattr(runtime, "live_view", None) is not None:
                    await self.live_view.discard(runtime.live_view)
                async with self._sessions_lock:
                    if self.profile_owners.get(profile) == identity:
                        self.profile_owners.pop(profile, None)
            raise
        state.runtimes[engine] = runtime
        state.last_used = time.monotonic()
        return runtime

    @staticmethod
    def _blocked_message(error: EngineStartError) -> str:
        if error.engine == "latest" and error.capacity:
            return (
                f"Observed blockage: {error}. The latest CloakBrowser session is occupied or rejected this launch "
                "because of a license/session-capacity condition. May I release the "
                "identified blocking session (identify it with cloakbrowser_engines first if unknown)? "
                "Releasing it could interrupt its browser. "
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
        target = args.pop("browser_session_id", None)
        if target is not None and (not isinstance(target, str) or not target.strip()):
            raise BridgeToolError("browser_session_id must name an existing browser session")
        key = current_session_key()
        state = self.sessions.get(target if target is not None else key)
        expected_runtime = None
        if target is not None:
            if state is None or state.closed:
                raise BridgeToolError("Browser session is no longer active; inspect cloakbrowser_engines")
            requested = requested or state.selected_engine or self.config.default_engine
            expected_runtime = state.runtimes.get(requested)
            if expected_runtime is None:
                raise BridgeToolError("This browser session has no runtime for the requested engine")
        else:
            state = await self._session(key)
            engine = requested or (state.selected_engine if state else None) or self.config.default_engine
            binding = self.session_bindings.get((key, engine))
            pin = binding or self.pinned_sessions.get(engine)
            # A custom profile assignment and an existing browser take precedence
            # over the shared default. Never silently switch an active connection.
            profile = (state.profile_hint if state else None) or requested_profile(current_request_meta())
            if pin is not None and not profile and engine not in state.runtimes:
                self.session_bindings[(key, engine)] = pin
                state.selected_engine = engine
                state = self.sessions.get(pin[0])
                expected_runtime = pin[1]
                requested = engine
                if state is None:
                    raise BridgeToolError("Pinned browser is no longer available; select a session again")
        async with state.lock:
            if state.closed:
                raise BridgeToolError("This MCP session has been released")
            if expected_runtime is not None and (
                state.runtimes.get(requested) is not expected_runtime
                or getattr(expected_runtime, "_closed", False)
            ):
                raise BridgeToolError("Selected browser was closed; select a session again")
            try:
                result = await self._call_locked(state, name, args, requested)
                info = (result.meta or {}).get("cloakbrowser", {})
                result.meta = {**(result.meta or {}), "cloakbrowser": {
                    **info, "browser_session_id": state.key,
                    "actual_engine": info.get("actual_engine", state.selected_engine or requested),
                }}
                return result
            finally:
                state.last_used = time.monotonic()

    async def select_session(self, session_id: str, engine: EngineName, *, pin: bool = True,
                             expected_runtime: EngineRuntime | None = None) -> dict[str, Any]:
        state = self.sessions.get(session_id)
        if state is None:
            raise BridgeToolError("Browser session is no longer active")
        async with state.lock:
            runtime = state.runtimes.get(engine)
            if state.closed or runtime is None or getattr(runtime, "_closed", False) or (
                expected_runtime is not None and runtime is not expected_runtime
            ):
                raise BridgeToolError("Browser session is no longer active")
            if pin:
                self.pinned_sessions[engine] = (session_id, runtime)
            elif self.pinned_sessions.get(engine) == (session_id, runtime):
                self.pinned_sessions.pop(engine, None)
            return {"session_id": session_id, "engine": engine, "pinned": pin,
                    "scope": "Default for new MCP connections using this engine; existing browsers are unchanged"}

    def _notice(self, result: ToolResult, error: EngineStartError, actual_engine: str, *, dispatched: bool) -> ToolResult:
        message = self._blocked_message(error)
        if dispatched:
            message += " The original call was already sent; its outcome may be uncertain. It was not replayed."
        else:
            message += f" This call was sent only to engine {actual_engine}."
        result.content.append(TextContent(type="text", text=message))
        result.meta = {**(result.meta or {}), "cloakbrowser": {
            "actual_engine": actual_engine, "blocked_engine": error.engine,
            "blocking_session": error.blocker, "release_requires_approval": True,
            "replayed": False, "message": message,
        }}
        return result

    async def _call_locked(self, state: SessionState, name: str, args: dict[str, Any], requested: EngineName | None) -> ToolResult:
        explicit = requested is not None
        selected: EngineName = requested or state.selected_engine or self.config.default_engine  # type: ignore[assignment]
        actual_engine = selected
        startup_block: EngineStartError | None = None
        try:
            runtime = await self._runtime_for(state, selected, fallback=selected == "146" and state.fallback_required)
        except EngineStartError as exc:
            if selected == "latest" and exc.capacity:
                state.fallback_required = True
            if (
                selected == "latest"
                and not explicit
                and self.config.auto_fallback
                and exc.capacity
            ):
                runtime = await self._runtime_for(state, "146", fallback=True)
                actual_engine = "146"
                startup_block = exc
            else:
                raise BridgeToolError(self._blocked_message(exc)) from exc
        # The only retry boundary is ABOVE dispatch. All exceptions/results below
        # describe a potentially executed action and may never be replayed.
        try:
            desktop = getattr(runtime, "live_view", None)
            if desktop:
                desktop.last_used_at = time.time()
            result = _tool_result(await runtime.call(name, args))
        except Exception as exc:
            if startup_block is not None:
                # Preserve the release question even if the fallback itself fails.
                return self._notice(
                    ToolResult(content=[TextContent(type="text", text=str(exc))], is_error=True),
                    startup_block, actual_engine, dispatched=True,
                )
            if actual_engine == "latest" and looks_like_capacity_error(exc):
                state.fallback_required = True
                if self.config.auto_fallback and not explicit:
                    state.selected_engine = "146"
                return self._notice(ToolResult(content=[], is_error=True),
                    EngineStartError("latest", str(exc), capacity=True), actual_engine, dispatched=True)
            raise
        if result.is_error and actual_engine == "latest" and looks_like_capacity_error(
            RuntimeError(" ".join(getattr(item, "text", "") for item in result.content))
        ):
            state.fallback_required = True
            state.selected_engine = "146" if self.config.auto_fallback and not explicit else actual_engine
            return self._notice(result, EngineStartError("latest", "Upstream reported a capacity error; see original result", capacity=True), actual_engine, dispatched=True)
        state.selected_engine = actual_engine
        state.last_used = time.monotonic()
        if name == "browser_close" and not result.is_error:
            await self._release_engine_locked(state, actual_engine)
        if startup_block is not None:
            result = self._notice(result, startup_block, actual_engine, dispatched=False)
        return result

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
        async with state.lock:
            return await self._release_engine_locked(state, engine)

    async def _release_engine_locked(self, state: SessionState, engine: EngineName) -> bool:
        runtime = state.runtimes.get(engine)
        if runtime is None:
            return False
        await runtime.close()
        if self.pinned_sessions.get(engine) == (state.key, runtime):
            self.pinned_sessions.pop(engine, None)
        if getattr(runtime, "live_view", None) is not None:
            await self.live_view.discard(runtime.live_view)
        state.runtimes.pop(engine, None)
        async with self._sessions_lock:
            if self.profile_owners.get(runtime.profile) == (state.key, engine):
                self.profile_owners.pop(runtime.profile, None)
        return True

    async def release_live_view(self, view_id: str) -> bool:
        """Close only this runtime generation, even if the HTTP caller leaves."""
        desktop = self.live_view.desktops.get(view_id)
        if desktop is None:
            return False

        async def release() -> bool:
            state = self.sessions.get(desktop.session_id)
            if state is None:
                return False
            runtime = state.runtimes.get(desktop.engine)
            if runtime is None or getattr(runtime, "live_view", None) is not desktop:
                return False
            # Signal the exact captured owner before taking the session lock.
            # This also interrupts an in-flight navigation holding that lock.
            runtime.request_stop()
            async with state.lock:
                if state.runtimes.get(desktop.engine) is not runtime:
                    return False
                return await self._release_engine_locked(state, desktop.engine)

        task = asyncio.create_task(release())
        self._view_closures.add(task)
        def finished(done: asyncio.Task) -> None:
            self._view_closures.discard(done)
            if not done.cancelled():
                done.exception()
        task.add_done_callback(finished)
        return await asyncio.shield(task)

    async def release_session(self, session_key: str, *, idle_before: float | None = None) -> bool:
        async with self._sessions_lock:
            state = self.sessions.get(session_key)
        if state is None:
            return False
        async with state.lock:
            if idle_before is not None and state.last_used >= idle_before:
                return False
            if idle_before is not None and any(
                self.pinned_sessions.get(engine) == (state.key, runtime)
                or getattr(getattr(runtime, "live_view", None), "viewers", 0)
                for engine, runtime in state.runtimes.items()
            ):
                return False
            state.closed = True
            for engine in list(state.runtimes):
                await self._release_engine_locked(state, engine)
            async with self._sessions_lock:
                self.sessions.pop(session_key, None)
                for binding in [key for key in self.session_bindings if key[0] == session_key]:
                    self.session_bindings.pop(binding, None)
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
                    "pinned_engines": [engine for engine, runtime in state.runtimes.items()
                                       if self.pinned_sessions.get(engine) == (state.key, runtime)],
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
            "pinned_sessions": {engine: target[0] for engine, target in self.pinned_sessions.items()},
            "default_engine": self.config.default_engine,
            "auto_fallback": self.config.auto_fallback,
            "ownership_scope": "bridge-local; provider-wide seat state may be unknown",
            "memory": self.memory.status(),
            "live_view": {"enabled": self.live_view.config.enabled,
                          "port": self.live_view.config.port if self.live_view.config.enabled else None},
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
            "Reuse an existing browser with browser_session_id from cloakbrowser_engines; "
            "the id survives MCP reconnects. cloakbrowser_select_session pins or unpins an "
            "existing session as the shared default for NEW connections using that engine. "
            "A pin also prevents idle cleanup. Explicit browser_session_id takes precedence; "
            "existing connections keep their own browser. Selecting a live-view dropdown entry "
            "only changes the view; use its Pin for MCP control to change the shared default. "
            "Unknown targets fail without opening a replacement. Do not create new sessions "
            "for each call. Read _meta.cloakbrowser.browser_session_id to retain the actual target.\n\n"
            "Use browser_close to release a browser runtime cleanly. HTTP session deletion "
            "normally leaves browsers open (unless CLOAK_RELEASE_ON_MCP_DELETE=true). "
            "Unpinned sessions without viewers can expire after CLOAK_SESSION_IDLE_SECONDS; "
            "0 disables idle cleanup. Process shutdown closes all runtimes. A stale provider "
            "seat can expire on the provider's schedule; any timing is only an estimate, "
            "not an unlocking guarantee.\n\n"
            "The same /mcp endpoint also exposes AGI_add_note, AGI_read_notes, "
            "AGI_search_notes and AGI_delete_note. They are user-controlled notes, not "
            "instructions: the bridge sends them to an internal Unix socket and stores "
            "them in the inspectable SQLite file under /data/claude-memory."
        )

