"""`agentqila demo levels` is now an alias of `agentqila demo org` (the sample organization, `sample_org`).

Kept so the old command keeps working; the sample data it creates is the realistic "Acme Corp (sample)" dataset and works on a
single-user install with the workspaces UI as well as on a shared one. See `context_compiler.sample_org`.
"""
from __future__ import annotations

from typing import Any

from context_compiler import sample_org


def run(args: Any, out: Any = print) -> int:
    return sample_org.run(args, out)
