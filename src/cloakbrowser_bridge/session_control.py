"""Client-scoped attachment, operator write grants and bounded user waits."""
from __future__ import annotations

import asyncio
import json
import secrets
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone

from fastmcp.tools.base import ToolResult
from mcp.types import TextContent

from .security import audit, read_operation, read_projection


class SessionError(RuntimeError):
    pass


@dataclass
class Access:
    client: str
    session_id: str
    engine: str
    runtime: object
    read_only: bool = True
    granted: bool = False
    pinned: bool = False
    request_id: str = field(default_factory=lambda: secrets.token_hex(16))
    pending: bool = False
    updated: float = field(default_factory=time.monotonic)


@dataclass
class UserWait:
    client: str
    session_id: str
    engine: str
    runtime: object
    id: str = field(default_factory=lambda: secrets.token_hex(16))
    event: asyncio.Event = field(default_factory=asyncio.Event)
    completed: bool = False
    updated: float = field(default_factory=time.monotonic)


class SessionControl:
    def __init__(self, bridge):
        self.bridge = bridge
        self.access: dict[tuple[str, int], Access] = {}
        self.waits: dict[str, UserWait] = {}

    def target(self, session_id, engine):
        state = self.bridge.sessions.get(session_id)
        runtime = state.runtimes.get(engine) if state and not state.closed else None
        if runtime is None or getattr(runtime, "_closed", False):
            raise SessionError("Browser session is no longer active; inspect cloakbrowser_sessions")
        return state, runtime

    def record(self, client, state, engine, runtime):
        key = (client, id(runtime))
        record = self.access.get(key)
        if record is None:
            record = Access(client, state.key, engine, runtime, read_only=client != state.key)
            self.access[key] = record
        return record

    async def attach(self, client, session_id, engine, *, read_only=True, pin=False):
        if client.startswith("request:") and (not read_only or pin):
            raise SessionError("Client pins and write approval require a stateful MCP connection; request IDs are not client identities")
        state, runtime = self.target(session_id, engine)
        record = self.record(client, state, engine, runtime)
        record.read_only = read_only
        record.pinned = pin or record.pinned
        record.updated = time.monotonic()
        if read_only:
            record.granted = False
            record.pending = False
        elif not record.granted:
            record.pending = True
        self.bridge.session_bindings[(client, engine)] = (state.key, runtime)
        self.bridge.client_engines[client] = engine
        result = await self.describe(state, engine, runtime)
        self.target(session_id, engine)
        result.update({"access": "read_write" if record.granted else "read_only",
                       "write_approval_pending": record.pending,
                       "approval_id": record.request_id if record.pending else None,
                       "client_pinned": record.pinned,
                       "note": "Only the operator can approve writes in Live View. No browser action was performed."})
        audit("attach", client_id=client, session_id=state.key, engine=engine, read_only=not record.granted)
        return result

    async def describe(self, state, engine, runtime):
        tabs = await runtime.inspect_tabs() if hasattr(runtime, "inspect_tabs") else None
        desktop = getattr(runtime, "live_view", None)
        created = getattr(runtime, "created_at", time.time())
        last = getattr(runtime, "last_used_at", created)
        return {"session_id": state.key, "engine": engine,
                "created_at": datetime.fromtimestamp(created, timezone.utc).isoformat(),
                "age_seconds": max(0, time.time() - created),
                "last_used_at": datetime.fromtimestamp(last, timezone.utc).isoformat(),
                "tabs": tabs, "tabs_status": "known" if tabs is not None else "unavailable",
                "owner": {"agent_client_id": state.key, "live_view": bool(desktop and desktop.ever_viewed),
                          "live_viewers": desktop.viewers if desktop else 0},
                "write_protected": bool(getattr(runtime, "protected", False) or (desktop and desktop.ever_viewed)),
                "live_view_url": f"/view/{desktop.id}" if desktop else None}

    async def list_sessions(self):
        entries = [(state, engine, runtime) for state in list(self.bridge.sessions.values())
                   if not state.closed for engine, runtime in list(state.runtimes.items())]
        results = await asyncio.gather(*(self.describe(*entry) for entry in entries))
        return {"sessions": [result for entry, result in zip(entries, results)
                             if entry[0].runtimes.get(entry[1]) is entry[2] and not entry[0].closed]}

    def authorize(self, client, state, engine, runtime, name, args):
        if read_operation(name, args):
            return
        if client.startswith("request:"):
            raise SessionError("Writing requires a stateful MCP connection; a request ID cannot identify an approved client")
        # Only the creating MCP connection may end its own runtime without
        # a write grant. An attachment, pin or supplied ID conveys no ownership.
        if name == "browser_close" and client == state.key and state.runtimes.get(engine) is runtime:
            return
        record = self.record(client, state, engine, runtime)
        desktop = getattr(runtime, "live_view", None)
        protected = getattr(runtime, "protected", False) or bool(desktop and desktop.ever_viewed)
        if record.granted:
            return
        if record.read_only or protected or client != state.key:
            audit("write_denied", client_id=client, session_id=state.key, engine=engine, tool=name)
            raise SessionError("This session is read-only. Request cloakbrowser_attach(read_only=false), "
                               "then wait for the user to approve this client in Live View. "
                               "No action was sent. Arbitrary evaluate code is not a read-only operation.")

    async def projection(self, runtime, args):
        projection = read_projection(args)
        if projection is None:
            return None
        tabs = await runtime.inspect_tabs()
        if not tabs:
            raise SessionError("No readable open tab; inspection did not create a page")
        tab = next((tab for tab in tabs if tab["current"]), tabs[0])
        value = {"url": tab["url"], "title": tab["title"]} if projection == "page" else tab[projection]
        return ToolResult(content=[TextContent(type="text", text=json.dumps(value, ensure_ascii=False))])

    def operator_requests(self, runtime):
        self.expire()
        return {"write_requests": [{"id": r.request_id, "client_id": r.client,
                                     "status": "approved" if r.granted else "pending"}
                                    for r in self.access.values() if r.runtime is runtime and (r.pending or r.granted)],
                "user_waits": [{"id": w.id, "client_id": w.client}
                               for w in self.waits.values() if w.runtime is runtime and not w.completed]}

    def operator_action(self, runtime, action, identifier, approved=True):
        self.expire()
        if action == "write":
            record = next((r for r in self.access.values() if r.runtime is runtime and r.request_id == identifier), None)
            if record is None or not (record.pending or record.granted):
                raise SessionError("This write request has expired")
            record.granted = approved
            record.read_only = not approved
            record.pending = False
            record.updated = time.monotonic()
            audit("write_approved" if approved else "write_revoked", client_id=record.client,
                  session_id=record.session_id, engine=record.engine)
            return {"approved": approved}
        wait = self.waits.get(identifier)
        if wait is None or wait.runtime is not runtime:
            raise SessionError("This wait request has expired")
        wait.completed = True
        wait.event.set()
        return {"completed": True}

    async def wait_for_user(self, client, session_id, engine, seconds=40, wait_id=None):
        if client.startswith("request:"):
            raise SessionError("User waits require a stateful MCP connection so repeated polls belong to the same client")
        if not 0 <= seconds <= 45:
            raise SessionError("wait_seconds must be between 0 and 45; repeat pending waits for longer periods")
        self.expire()
        _, runtime = self.target(session_id, engine)
        if wait_id:
            wait = self.waits.get(wait_id)
            if wait is None or wait.client != client or wait.runtime is not runtime:
                raise SessionError("Wait ID is expired or belongs to another client/session")
        else:
            wait = next((w for w in self.waits.values() if w.client == client and w.runtime is runtime and not w.completed), None)
            if wait is None:
                wait = UserWait(client, session_id, engine, runtime)
                self.waits[wait.id] = wait
        wait.updated = time.monotonic()
        try:
            # Leave time for JSON serialization and transport below the 45s cap.
            await asyncio.wait_for(wait.event.wait(), timeout=min(seconds, 40))
        except TimeoutError:
            pass
        wait.updated = time.monotonic()
        state = self.bridge.sessions.get(session_id)
        alive = bool(state and state.runtimes.get(engine) is runtime and not getattr(runtime, "_closed", False))
        return {"wait_id": wait.id, "session_id": session_id, "engine": engine,
                "status": "closed" if not alive else "completed" if wait.completed else "pending",
                "retry_after_seconds": 0 if alive and not wait.completed else None,
                "note": "Repeat with the same wait_id while pending. The user clicks Done in Live View. No browser script is blocked."}

    def protected_from_cleanup(self, runtime):
        return any(r.runtime is runtime and (r.pinned or r.granted or r.pending) for r in self.access.values()) or any(
            w.runtime is runtime and not w.completed for w in self.waits.values())

    def detach_client(self, client):
        self.access = {key: r for key, r in self.access.items() if r.client != client}
        for identifier, wait in list(self.waits.items()):
            if wait.client == client:
                wait.event.set()
                self.waits.pop(identifier, None)

    def release_runtime(self, runtime):
        self.access = {key: r for key, r in self.access.items() if r.runtime is not runtime}
        for wait in self.waits.values():
            if wait.runtime is runtime:
                wait.event.set()

    def expire(self):
        cutoff = time.monotonic() - 900
        for record in self.access.values():
            if record.pending and record.updated < cutoff:
                record.pending = False
        for identifier, wait in list(self.waits.items()):
            if wait.updated < cutoff:
                wait.event.set()
                self.waits.pop(identifier, None)
