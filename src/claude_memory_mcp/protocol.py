from __future__ import annotations

from typing import Any, Callable

from .store import MemoryStore


TOOL_NAMES = (
    "AGI_add_note",
    "AGI_read_notes",
    "AGI_search_notes",
    "AGI_delete_note",
)


def dispatch(store: MemoryStore, method: str, params: dict[str, Any]) -> Any:
    handlers: dict[str, Callable[..., Any]] = {
        "_health": store.health,
        "AGI_add_note": store.add_note,
        "AGI_read_notes": store.read_notes,
        "AGI_search_notes": store.search_notes,
        "AGI_delete_note": store.delete_note,
    }
    handler = handlers.get(method)
    if handler is None:
        raise KeyError(f"unknown memory tool: {method}")
    return handler(**params)
