# Naming

The product is **AgentQila** (formerly Context Compiler). "Qila" is Hindi for fortress. The short form is **AQ**.

The command line is `agentqila`, with `aq` as the short alias. The old commands `context-compiler` and `cc` still work as deprecated aliases. The PyPI distribution is `agentqila`.

Internal identifiers keep the historical `cc` / `CC` prefix so existing installs, databases and integrations keep working:

| Kind | Stays as |
|---|---|
| Python import package | `context_compiler` |
| Rust crates | `cc-*` |
| Database tables and functions | `cc_*` |
| Environment variables | `CC_*` |
| HTTP headers | `X-CC-*` |
| Metric names | `cc_*` |
| Endpoints | `/__cc_*` |
| Token and key prefixes | `ccwt_` and the other `cc*` prefixes |
| State directory | `~/.context-compiler` |

`AQ_` environment variables and `X-AQ-` headers are planned as aliases; until they ship, use the `CC_` and `X-CC-` names documented on each page.
