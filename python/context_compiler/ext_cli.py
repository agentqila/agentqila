"""`agentqila ext init | validate | test | pack | keygen | install | list | enable | disable | remove | kill`.

A thin wrapper: every verdict is Rust (`cc_ext`, through `ext_core.op`). This module reads directories and archives, hashes
files, and keeps the LOCAL store (single user / air-gapped): `$CC_EXT_HOME` or `~/.context-compiler/extensions/state.json` plus a copy of
each installed extension. The dashboard's Admin > Extensions page uses the database store instead (ext_api); the two do not sync
yet. Nothing here calls a vendor; `test` calls only the server you point it at, through the same egress check as a real call."""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sys
import zipfile
from pathlib import Path
from typing import Any, Optional

from context_compiler import ext_core as xc

MANIFEST = "cc-extension.json"
TEMPLATES = Path(__file__).resolve().parent / "ext_templates"
TIERS = {"pack": "pack", "widget": "widget", "connector-python": "connector-python", "connector-go": "connector-go", "connector-rust": "connector-rust"}
SKIP_DIRS = {"dist", ".git", "__pycache__", "node_modules", ".venv"}
ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,39}\.[a-z0-9][a-z0-9-]{1,39}$")


def home() -> Path:
    return Path(os.environ.get("CC_EXT_HOME") or (Path.home() / ".context-compiler" / "extensions"))


def _state_path() -> Path:
    return home() / "state.json"


def load_state() -> dict:
    try:
        return json.loads(_state_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save_state(st: dict) -> None:
    home().mkdir(parents=True, exist_ok=True)
    tmp = _state_path().with_suffix(".tmp")
    tmp.write_text(json.dumps(st, indent=2, sort_keys=True), encoding="utf-8")
    os.replace(tmp, _state_path())


def _out(out, text: str = "") -> None:
    out.write(text + "\n")


# ---- init ----------------------------------------------------------------------------------------------------------------

#: `ext new <kind>`: what a person wants to build, mapped to the template that scaffolds it.
NEW_KINDS = {"widget": "widget", "connector-preset": "pack", "pack": "pack", "extension": "connector-python"}


def init(target: str, tier: str, ext_id: str, out=None) -> int:
    out = out or sys.stdout
    if tier not in TIERS:
        _out(out, f"unknown tier {tier!r}: choose one of {', '.join(TIERS)}")
        return 2
    dest = Path(target)
    ext_id = ext_id or f"me.{re.sub(r'[^a-z0-9-]+', '-', dest.name.lower()).strip('-') or 'extension'}"
    if not ID_RE.match(ext_id):
        _out(out, f"bad id {ext_id!r}: use publisher.name in lower-case letters, digits and dashes (for example acme.splunk-hec)")
        return 2
    if dest.exists() and any(dest.iterdir()):
        _out(out, f"{dest} is not empty; nothing was written")
        return 2
    publisher, name = ext_id.split(".", 1)
    subs = {"{{id}}": ext_id, "{{publisher}}": publisher, "{{name}}": name.replace("-", " ").title()}
    src = TEMPLATES / TIERS[tier]
    for f in sorted(p for p in src.rglob("*") if p.is_file()):
        rel = f.relative_to(src)
        # go and rust tiers are note-only: they carry the python tier's manifest
        text = f.read_text(encoding="utf-8")
        for k, v in subs.items():
            text = text.replace(k, v)
        (dest / rel).parent.mkdir(parents=True, exist_ok=True)
        (dest / rel).write_text(text, encoding="utf-8")
    if tier in ("connector-go", "connector-rust"):
        m = (TEMPLATES / "connector-python" / MANIFEST).read_text(encoding="utf-8")
        for k, v in subs.items():
            m = m.replace(k, v)
        (dest / MANIFEST).write_text(m, encoding="utf-8")
    _out(out, f"created {tier} extension {ext_id} in {dest}")
    _out(out, f"next: cc ext validate {dest}")
    return 0


# ---- reading a source (a directory, a manifest file, or a packed zip) --------------------------------------------------------

def _hash_tree(root: Path) -> dict:
    files = {}
    for p in sorted(root.rglob("*")):
        rel = p.relative_to(root).as_posix()
        if p.is_file() and rel != MANIFEST and not (set(p.relative_to(root).parts) & SKIP_DIRS):
            files[rel] = hashlib.sha256(p.read_bytes()).hexdigest()
    return files


def read_source(path: str) -> tuple:
    """(manifest dict, {path: sha256} of the files actually present, root Path or None, error)."""
    p = Path(path)
    try:
        if p.is_file() and p.suffix == ".zip":
            with zipfile.ZipFile(p) as z:
                names = [n for n in z.namelist() if not n.endswith("/")]
                if any(n.startswith(("/", "\\")) or ".." in Path(n).parts for n in names):
                    return None, None, None, "the archive holds an unsafe path"
                if sum(i.file_size for i in z.infolist()) > 50_000_000:
                    return None, None, None, "the archive is larger than 50 MB unpacked"
                manifest = json.loads(z.read(MANIFEST).decode("utf-8"))
                files = {n: hashlib.sha256(z.read(n)).hexdigest() for n in names if n != MANIFEST}
            return manifest, files, p, ""
        if p.is_file():
            return xc.op("validate_text", {"text": p.read_text(encoding="utf-8")}).get("manifest"), None, None, ""
        mf = p / MANIFEST
        if not mf.is_file():
            return None, None, None, f"no {MANIFEST} in {p}"
        r = xc.op("validate_text", {"text": mf.read_text(encoding="utf-8")})
        return r.get("manifest"), _hash_tree(p), p, ""
    except (OSError, ValueError, KeyError, zipfile.BadZipFile) as e:
        return None, None, None, f"could not read {path} ({type(e).__name__})"


def trusted() -> dict:
    from context_compiler.ext_api import trusted_keys
    return trusted_keys()


def review_source(path: str, check_files: bool = True) -> tuple:
    """(review dict, manifest, files, root, error)."""
    from context_compiler.ext_api import review
    manifest, files, root, err = read_source(path)
    if err or not isinstance(manifest, dict):
        return None, None, None, None, err or "the manifest is not an object"
    integ = manifest.get("integrity") or {}
    # an unsealed working directory has no file list yet: nothing to compare until `pack`
    use_files = files if (check_files and files is not None and integ.get("files") is not None) else None
    return review(manifest, use_files), manifest, files, root, ""


def print_review(rv: dict, out) -> None:
    if rv["problems"]:
        _out(out, "problems:")
        for p in rv["problems"]:
            _out(out, f"  - {p.get('path') or '(manifest)'}: {p['code']}: {p['message']}")
    if rv.get("summary"):
        s = rv["summary"]
        _out(out, f"{s['id']} {s['version']} ({s['kind']}) by {(s.get('publisher') or {}).get('name', '?')}")
        _out(out, f"risk: {'RISKY' if s['risky'] else 'low'}   integrity: {rv['integrity']['label']}")
        for it in rv["classify"].get("items", []):
            _out(out, f"  {'!' if it['risky'] else ' '} {it['permission']}: {it['words']}")
        for pr in rv["integrity"]["problems"]:
            _out(out, f"  ! {pr['code']}: {pr['message']}")
        if rv.get("applies"):
            a = rv["applies"]
            _out(out, f"applies on install: {a['applied'] or 'nothing'}; stored only (not applied by this build): {a['not_applied'] or 'nothing'}")


def validate(path: str, as_json: bool = False, out=None) -> int:
    out = out or sys.stdout
    rv, _m, _f, _r, err = review_source(path)
    if rv is None:
        _out(out, err)
        return 2
    if as_json:
        _out(out, json.dumps(rv, indent=2))
    else:
        print_review(rv, out)
        _out(out, "OK" if rv["ok"] else "NOT OK")
    return 0 if rv["ok"] else 1


# ---- test (conformance) ---------------------------------------------------------------------------------------------------------

def test(path: str, endpoint: str = "", secret_env: str = "", timeout_ms: int = 0, as_json: bool = False, out=None, call=None) -> int:
    out = out or sys.stdout
    rv, manifest, _f, _r, err = review_source(path, check_files=False)
    if rv is None:
        _out(out, err)
        return 2
    if not rv["ok"] or not rv.get("summary"):
        print_review(rv, out)
        _out(out, "the manifest is not valid, so the conformance suite was not run")
        return 1
    s = rv["summary"]
    if s["kind"] == "pack":
        print_review(rv, out)
        _out(out, "a declarative pack has no server: validated only (nothing to run a conformance suite against)")
        return 0
    remote = manifest.get("remote") or {}
    ref = (secret_env and f"env:{secret_env}") or remote.get("secret_ref", "")
    secret = xc.resolve_secret(ref) if ref else None
    if not secret:
        _out(out, f"the signing secret is not set: export the variable named by {ref or 'remote.secret_ref'} (the value is never printed)")
        return 2
    target = endpoint or remote.get("endpoint", "")
    egress = xc.op("remote_egress", {"hosts": [p.split(":", 1)[1] for p in manifest["permissions"] if p.startswith("egress:")] + ([_host(target)] if endpoint else []),
                                      "url": target, "shared": xc.shared_mode()})
    if not egress.get("ok"):
        _out(out, f"refused to call {target}: {egress.get('reason')}")
        return 2
    rep = xc.run_conformance(s["kind"], target, secret, s["id"], timeout_ms or int(remote.get("timeout_ms", 2000)), **({"call": call} if call else {}))
    if as_json:
        _out(out, json.dumps(rep, indent=2))
    else:
        for r in rep["results"]:
            _out(out, f"  {'PASS' if r['ok'] else 'FAIL'}  {r['name']}: {r['detail']}")
        _out(out, f"{rep['passed']} passed, {rep['failed']} failed")
    return 0 if rep["ok"] else 1


def _host(url: str) -> str:
    from urllib.parse import urlsplit
    return (urlsplit(url).hostname or "")


# ---- keygen and pack ---------------------------------------------------------------------------------------------------------------

def keygen(out_file: str, out=None) -> int:
    out = out or sys.stdout
    seed = os.urandom(32).hex()
    pub = xc.op("pubkey", {"seed": seed})
    p = Path(out_file)
    if p.exists():
        _out(out, f"{p} exists; not overwritten")
        return 2
    p.write_text(seed + "\n", encoding="utf-8")
    try:
        os.chmod(p, 0o600)
    except OSError:
        pass
    _out(out, f"private seed written to {p} (keep it secret; never commit it)")
    _out(out, f"public key: {pub}")
    _out(out, "an install trusts it with CC_EXT_TRUSTED_KEYS=<key-id>=<public key>")
    return 0


def sign_seed(key_file: str, key_id: str = "release", out_file: str = "community-seed.signed.json", force: bool = False, out=None) -> int:
    """Sign the bundled community seed (Rust: `community_sign_seed`) with a private seed file. Writes the signed index; the private
    key is read, used and never written anywhere. Prints the public key an install trusts with CC_EXT_TRUSTED_KEYS."""
    out = out or sys.stdout
    try:
        seed = Path(key_file).read_text(encoding="utf-8").strip()
    except OSError:
        _out(out, "could not read the key file")
        return 2
    dest = Path(out_file)
    if dest.exists() and not force:
        _out(out, f"{dest} exists; not overwritten (use --force)")
        return 2
    r = xc.op("community_sign_seed", {"index": xc.op("community_seed"), "seed": seed, "key_id": key_id})
    if "error" in r:
        _out(out, {"bad_seed": "the key file must hold a 64-hex seed (made by `ext keygen`)", "bad_key_id": "--key-id must be 1 to 80 characters"}.get(r["error"], "could not sign"))
        return 2
    dest.write_text(json.dumps(r["index"], indent=2, sort_keys=True) + "\n", encoding="utf-8")
    _out(out, f"signed index written to {dest} ({len(r['index']['items'])} items, key id {key_id})")
    _out(out, f"public key: {r['public_key']}")
    _out(out, f"an install trusts the items with CC_EXT_TRUSTED_KEYS={key_id}={r['public_key']}")
    return 0


def pack(path: str, sign_key: str = "", key_id: str = "", out=None) -> int:
    out = out or sys.stdout
    root = Path(path)
    manifest, files, _r, err = read_source(path)
    if err or not isinstance(manifest, dict) or not root.is_dir():
        _out(out, err or "pack needs an extension directory")
        return 2
    seed = None
    if sign_key:
        try:
            seed = Path(sign_key).read_text(encoding="utf-8").strip()
        except OSError:
            _out(out, "could not read the signing key file")
            return 2
        if not key_id:
            _out(out, "--key-id is required with --sign-key")
            return 2
    sealed = xc.op("seal", {"manifest": manifest, "files": files, "seed": seed, "key_id": key_id})
    if "error" in sealed:
        _out(out, f"could not seal: {sealed['error']}")
        return 2
    v = xc.op("validate", {"manifest": sealed})
    if not v["ok"]:
        print_review({"problems": v["problems"]}, out)
        _out(out, "not packed: fix the problems above")
        return 1
    dist = root / "dist"
    dist.mkdir(exist_ok=True)
    name = f"{v['summary']['id']}-{v['summary']['version']}.zip"
    with zipfile.ZipFile(dist / name, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr(MANIFEST, json.dumps(sealed, indent=2, sort_keys=True))
        for rel in sorted(files):
            z.write(root / rel, rel)
    _out(out, f"packed {dist / name}")
    _out(out, f"content hash {v['summary']['content_hash']}  ({'signed with key ' + key_id if seed else 'unsigned'})")
    return 0


# ---- local store: install, list, enable, disable, remove, kill ------------------------------------------------------------------

def _flags() -> dict:
    return xc.flags(os.environ, False)


def _verdict(out, d: dict) -> int:
    _out(out, d.get("words") or d.get("code", ""))
    return 0 if d.get("allowed") else 1


def _need_flag(out) -> bool:
    if _flags()["extensions"]:
        return True
    _out(out, "extensions are switched off for this install: set CC_EXTENSIONS=on (feature `extensions`) and try again")
    return False


def install(path: str, allow_unsigned: bool = False, out=None) -> int:
    out = out or sys.stdout
    rv, manifest, files, root, err = review_source(path)
    if rv is None:
        _out(out, err)
        return 2
    if not rv.get("summary"):
        print_review(rv, out)
        return 1
    s, ver = rv["summary"], rv["integrity"]
    st = load_state()
    old = st.get(s["id"])
    updating = bool(old and old["status"] != "removed")
    d = xc.op("lifecycle", {"action": "update" if updating else "install", "status": old["status"] if old else "", "kind": s["kind"], "new_kind": s["kind"],
                            "risky": s["risky"], "shared": False, "hash_ok": ver["hash_ok"] and ver["files_ok"], "signature": ver["signature"],
                            "allow_unsigned": allow_unsigned, "flags": _flags(), "old_version": old["version"] if old else "", "new_version": s["version"],
                            "old_permissions": old["permissions"] if old else [], "new_permissions": s["permissions"]})
    if not d["allowed"]:
        print_review(rv, out)
        return _verdict(out, d) or 1
    dest = home() / "installed" / s["id"]
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True)
    (dest / MANIFEST).write_text(json.dumps(manifest, indent=2, sort_keys=True), encoding="utf-8")
    if root is not None and root.is_dir():
        for rel in files or {}:
            (dest / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(root / rel, dest / rel)
    elif root is not None:
        with zipfile.ZipFile(root) as z:
            for n in z.namelist():
                if not n.endswith("/") and n != MANIFEST:
                    (dest / n).parent.mkdir(parents=True, exist_ok=True)
                    (dest / n).write_bytes(z.read(n))
    keep = d["new_status"] if updating else "installed"
    st[s["id"]] = {"status": keep, "enabled_scopes": d.get("enabled_scopes", []) if updating else [], "version": s["version"], "kind": s["kind"],
                   "risky": s["risky"], "permissions": s["permissions"], "signature": ver["signature"], "content_hash": s["content_hash"]}
    save_state(st)
    print_review(rv, out)
    _out(out, f"{'updated' if updating else 'installed'} {s['id']} {s['version']} ({keep}). " + d.get("words", ""))
    return 0


def list_installed(as_json: bool = False, out=None) -> int:
    out = out or sys.stdout
    st = {k: v for k, v in load_state().items() if v["status"] != "removed"}
    if as_json:
        _out(out, json.dumps(st, indent=2))
        return 0
    if not st:
        _out(out, "no extensions installed")
        return 0
    _out(out, f"{'ID':32} {'VERSION':10} {'KIND':11} {'STATUS':10} {'RISK':6} SIGNATURE")
    for k, v in sorted(st.items()):
        _out(out, f"{k:32} {v['version']:10} {v['kind']:11} {v['status']:10} {'risky' if v['risky'] else 'low':6} {v['signature']}")
    return 0


def _record(ext_id: str, out) -> Optional[dict]:
    r = load_state().get(ext_id)
    if not r or r["status"] == "removed":
        _out(out, f"{ext_id} is not installed")
        return None
    return r


def _life(r: dict, action: str, **extra) -> dict:
    inst = home() / "installed" / extra.pop("ext_id")
    manifest = json.loads((inst / MANIFEST).read_text(encoding="utf-8"))
    files = _hash_tree(inst)
    ver = xc.op("verify", {"manifest": manifest, "files": files if (manifest.get("integrity") or {}).get("files") is not None else None, "trusted": trusted()})
    hash_ok = ver["hash_ok"] and ver["files_ok"] and ver["content_hash"] == r["content_hash"]
    return xc.op("lifecycle", {"action": action, "status": r["status"], "enabled_scopes": r["enabled_scopes"], "kind": r["kind"], "risky": r["risky"],
                               "shared": False, "hash_ok": hash_ok, "signature": ver["signature"] if hash_ok else "invalid", "allow_unsigned": True,
                               "flags": _flags(), "requester": "local", **extra})


def _change(ext_id: str, action: str, out, *, yes: bool = False, scope: str = "instance") -> int:
    out = out or sys.stdout
    if action in ("review", "enable") and not _need_flag(out):
        return 1
    r = _record(ext_id, out)
    if r is None:
        return 1
    st = load_state()
    d = _life(r, action, ext_id=ext_id, scope=scope)
    if action == "enable" and d.get("allowed") and r["risky"] and not yes:
        _out(out, "this extension asks for RISKY permissions:")
        for p in r["permissions"]:
            cl = xc.op("classify", {"permissions": [p]})
            it = cl["items"][0]
            _out(out, f"  {'!' if it['risky'] else ' '} {it['permission']}: {it['words']}")
        _out(out, "re-run with --yes to confirm (on a local install the confirmation is the approval)")
        return 1
    if not d.get("allowed"):
        return _verdict(out, d)
    rec = st[ext_id]
    rec["status"] = d["new_status"]
    rec["enabled_scopes"] = d.get("enabled_scopes", [])
    save_state(st)
    _out(out, f"{ext_id}: {d['new_status']}. {d.get('words', '')}".strip())
    return 0


def review_installed(ext_id: str, out=None) -> int:
    out = out or sys.stdout
    r = _record(ext_id, out)
    if r is None:
        return 1
    for p in r["permissions"]:
        it = xc.op("classify", {"permissions": [p]})["items"][0]
        _out(out, f"  {'!' if it['risky'] else ' '} {it['permission']}: {it['words']}")
    return _change(ext_id, "review", out)


def ext_cli(args: Any, out=None) -> int:
    out = out or sys.stdout
    c = args.ext_command
    if c == "init":
        return init(args.dir, args.tier, args.id, out)
    if c == "new":
        return init(args.dir, NEW_KINDS[args.kind], args.id, out)
    if c == "validate":
        return validate(args.path, args.json, out)
    if c == "test":
        return test(args.path, args.endpoint, args.secret_env, args.timeout_ms, args.json, out)
    if c == "keygen":
        return keygen(args.out, out)
    if c == "sign-seed":
        return sign_seed(args.key, args.key_id, args.out, args.force, out)
    if c == "pack":
        return pack(args.dir, args.sign_key, args.key_id, out)
    if c == "install":
        return install(args.path, args.allow_unsigned, out)
    if c == "list":
        return list_installed(args.json, out)
    if c == "review":
        return review_installed(args.id, out)
    if c == "enable":
        return _change(args.id, "enable", out, yes=args.yes)
    if c == "disable":
        return _change(args.id, "disable", out, scope="all")
    if c == "kill":
        return _change(args.id, "kill", out)
    if c == "unkill":
        return _change(args.id, "unkill", out)
    if c == "remove":
        return _change(args.id, "remove", out)
    _out(out, f"unknown ext command {c!r}")
    return 2
