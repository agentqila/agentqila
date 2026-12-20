"""One module per scenario. Each defines NAME, DESCRIPTION and run(ctx) (see ../README.md)."""
from __future__ import annotations

import importlib
import pkgutil


def available() -> dict:
    out = {}
    for m in pkgutil.iter_modules(__path__):
        if m.name.startswith("_"):
            continue
        mod = importlib.import_module(f"{__name__}.{m.name}")
        if hasattr(mod, "run") and hasattr(mod, "NAME"):
            out[mod.NAME] = mod
    return dict(sorted(out.items()))
