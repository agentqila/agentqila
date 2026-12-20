"""AQ_* environment aliases for the CC_* settings.

The product is AgentQila, so its public setting names are `AQ_<NAME>`. The code and the native core still read
`CC_<NAME>`; `apply()` copies every `AQ_<NAME>` into `CC_<NAME>` once, when the package is imported, so both
spellings work everywhere without touching the places that read a setting. When both are set the `AQ_` value wins
(it is the newer, public name). `CC_` stays supported and is not deprecated here.
"""
from __future__ import annotations

import os
from typing import MutableMapping, Optional

PUBLIC = "AQ_"
LEGACY = "CC_"


def apply(environ: Optional[MutableMapping[str, str]] = None) -> list:
    """Copy each AQ_<NAME> to CC_<NAME> in `environ` (the process environment by default). Returns the legacy names
    that were set from an alias, sorted. An empty AQ_ value is a value like any other (it can blank a CC_ setting)."""
    env = os.environ if environ is None else environ
    set_names = []
    for key in list(env.keys()):
        if key.startswith(PUBLIC) and len(key) > len(PUBLIC):
            legacy = LEGACY + key[len(PUBLIC):]
            if env.get(legacy) != env[key]:
                env[legacy] = env[key]
            set_names.append(legacy)
    return sorted(set_names)
