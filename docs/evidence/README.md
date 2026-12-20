# Evidence index

Rule: counts only, synthetic unless stated, one model. Each record holds counts, rates, sizes and costs, never prompts,
answers or keys. A record is evidence about a mechanism; it is not a promise about any other workload.

| Record | Kind | Headline result |
|---|---|---|
| [Stale truncation, Haiku, 2026-11-04](2026-11-04-stale-truncation-haiku/README.md) | synthetic, one model (`claude-haiku-5-5`) | When the needed content is recent, in the kept head or tail, or duplicated, truncation changed no answer and cut input tokens by 52 to 60 percent; when the answer needs the cut middle or an old write input, 0 of 72 samples were answered (original 100 percent). |
| [Compression diagnostic, 2026-11-04](2026-11-04-compression-diagnostic/README.md) | measured on one developer's install (read-only) | The live proxy saved 0.46 percent of request bytes and 0.38 percent of input cost over 42,263 requests; mostly by design (tool output is not rewritten by the compiler, nothing to remove from tight text, cached history is not touched). |
| [Compression matrix, Haiku, 2026-11-05](2026-11-05-compression-matrix-haiku/README.md) | synthetic, one model (`claude-haiku-5-5`) | JSON to TOON on JSON arrays is the only cell proposed always on (49.91 percent saved, +5.0 points); head-and-tail truncation lost up to 100 points; BM25 saved 83 to 97 percent and lost nothing on HTML, logs, stack traces and prose, but lost 70 to 87.5 points on JSON, grep hits and tables. |

Other record in this directory: `2026-11-05-matrix-savings-offline` (offline savings counts for the matrix tooling).
