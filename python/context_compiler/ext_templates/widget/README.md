# {{name}}

A widget pack for AgentQila. A widget is data, not code: the app draws it from the schema in `cc-extension.json`, so no
script of yours ever runs in the dashboard.

Edit `provides.widgets[0].spec`: `kind` is `stat`, `series`, `bar`, `table` or `panel`; `metric` and `dimension` come from the
widget registry (the validator names the allowed values when you get one wrong). The `data.read:<group>` permission says which
figures it reads; keep it as small as you can, because the review shows it to the administrator.

```
cc ext validate .        # check the manifest and see the permission review
cc ext pack .            # seal hashes (and sign with --sign-key) into dist/
cc ext install .         # install locally (needs CC_EXTENSIONS=on)
```

To list it in the Community catalog, see Build on AgentQila in the documentation.
