# {{name}}

An out-of-process connector (contract 1). `server.py` is a complete, standard-library-only server.

```
export MY_EXT_SECRET=choose-a-long-random-secret
python server.py &            # listens on 127.0.0.1:8799
cc ext validate .             # manifest and permission review
cc ext test .                 # conformance suite against the running server
cc ext pack .                 # seal and (optionally) sign into dist/
```

Rules the suite checks: a bad or missing signature and a stale timestamp get 401/403, a body that is not JSON gets 4xx, an unknown
contract is refused, a valid call answers `{"ok": true}` within the timeout, `GET /v1/health` answers `{"ok": true, "contract": 1}`.

Change `egress:127.0.0.1` and `remote.endpoint` in `cc-extension.json` to the host you deploy on. The manifest must declare every host
you call; an undeclared host is refused.
