# {{name}}

A declarative pack for AgentQila. It contains data only: no code runs and nothing is called.

Sections you can add under `provides` in `cc-extension.json` (all optional, at least one required):

- `connector_presets`: a connector kind plus a config. Secrets are references (`env:NAME`), never values.
- `dashboards` / `widgets`: `{ "id", "page", "spec" }` validated by the widget registry. Needs the `ui.widget` permission.
- `judges`, `rule_packs`: accepted and stored; this build does not apply them yet.

```
cc ext validate .        # check the manifest and see the permission review
cc ext pack .            # seal hashes (and sign with --sign-key) into dist/
cc ext install .         # install locally (needs CC_EXTENSIONS=on)
```
