#!/usr/bin/env python3
"""Narrow, fail-closed build-time patch: listing tabs must not create a tab."""
from pathlib import Path
import sys


def patch(root: Path):
    paths = list(root.glob("**/playwright-core/lib/coreBundle.js"))
    if not paths:
        raise RuntimeError("Cannot locate the upstream tab implementation")
    for path in paths:
        text = path.read_text()
        start = text.index('name: "browser_tabs"')
        end = text.index("tabs_default =", start)
        section = text[start:end]
        old = 'case "list": {\n            await context.ensureTab();\n            break;'
        new = 'case "list": {\n            // Cloak bridge: inspection never creates tabs.\n            break;'
        if section.count(old) != 1:
            raise RuntimeError("Upstream tab implementation changed; review the read-only patch")
        text = text[:start] + section.replace(old, new) + text[end:]
        guard = 'handle: async (context, params2, response2, signal) => {\n      const tab2 = await context.ensureTab();'
        if text.count(guard) != 1:
            raise RuntimeError("Upstream tab wrapper changed; review read-only startup guard")
        text = text.replace(guard, 'handle: async (context, params2, response2, signal) => {\n      if (tool.schema.type === "readOnly" && !context.tabs().length)\n        throw new Error("No open tab; a read-only operation cannot create one");\n      const tab2 = await context.ensureTab();')
        path.write_text(text)
    print(f"Patched read-only tab enumeration in {len(paths)} upstream bundles")


if __name__ == "__main__":
    patch(Path(sys.argv[1]))
