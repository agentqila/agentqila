#!/usr/bin/env python3
"""Lint the public documentation.

Fails (exit 1) on:
  * a relative link that points at a file that does not exist, or at a heading that does not exist in a Markdown file;
  * an mkdocs.yml nav entry that names a missing page, or a page under docs-site/docs that is not in the nav;
  * a shell command in a code block that names a file, script, compose file or compose service that does not exist, or
    a command that is not one this repository provides (pyproject scripts and `context-compiler` subcommands are
    read from the source, so the check follows the code);
  * a `import context_compiler.<module>` line in a Python block whose module does not exist;
  * a code block tagged `planned` anywhere but the quick start page (the one place planned commands live).

A block whose info string contains the word `planned` is not checked for existence: it is the marker for commands that
are not built yet. Run from anywhere: `python scripts/check_docs.py`. Standard library only.
"""
from __future__ import annotations

import re
import shlex
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
QUICK_START = "docs-site/docs/getting-started/quick-start.md"
SHELL_LANGS = {"bash", "sh", "shell", "console", "powershell", "ps1", "cmd", "zsh"}
ALLOWED_TOOLS = {"git", "pip", "pip3", "maturin", "npm", "npx", "cargo", "claude", "docker", "export", "set", "source",
                 "cd", "cp", "python", "python3", "sh", "bash", "mkdocs", "wasm-pack"}
FENCE = re.compile(r"^\s*(`{3,}|~{3,})\s*([^\s`]*)\s*(.*)$")
LINK = re.compile(r"(?<!\!)\[[^\]]*\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")
HEADING = re.compile(r"^\s{0,3}(#{1,6})\s+(.*?)\s*#*\s*$")
FILE_EXTS = (".py", ".sh", ".yml", ".yaml", ".json", ".toml", ".md", ".js", ".rs")


def doc_files() -> list:
    files = [ROOT / n for n in ("README.md", "SECURITY.md", "CODE_OF_CONDUCT.md", "CONTRIBUTING.md",
                                ".github/PULL_REQUEST_TEMPLATE.md")]
    files += sorted((ROOT / "docs-site" / "docs").rglob("*.md"))
    files += sorted((ROOT / ".github" / "ISSUE_TEMPLATE").glob("*.md"))
    return [f for f in files if f.exists()]


def rel(p: Path) -> str:
    return p.relative_to(ROOT).as_posix()


def slug(text: str) -> str:
    text = re.sub(r"`([^`]*)`", r"\1", text)
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text)
    text = text.strip().lower()
    text = re.sub(r"[^\w\- ]", "", text)
    return text.replace(" ", "-")


def split_blocks(text: str):
    """Yield (kind, lineno, payload): ("text", n, line) outside fences, ("block", n, (lang, info, lines)) for a fence."""
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        m = FENCE.match(lines[i])
        if m:
            fence, lang, info = m.group(1), m.group(2).lower(), m.group(3).lower()
            start = i
            body = []
            i += 1
            while i < len(lines) and not (lines[i].strip().startswith(fence[0] * len(fence)) and not FENCE.match(lines[i]).group(2)):
                body.append(lines[i].strip())
                i += 1
            yield "block", start + 1, (lang, info, body)
        else:
            yield "text", i + 1, lines[i]
        i += 1


def headings_of(path: Path, cache: dict) -> set:
    if path not in cache:
        found, seen = set(), {}
        for kind, _, payload in split_blocks(path.read_text(encoding="utf-8")):
            if kind != "text":
                continue
            m = HEADING.match(payload)
            if m:
                s = slug(m.group(2))
                n = seen.get(s, 0)
                seen[s] = n + 1
                found.add(s if n == 0 else f"{s}-{n}")
        cache[path] = found
    return cache[path]


def check_links(path: Path, errors: list, cache: dict) -> None:
    for kind, n, payload in split_blocks(path.read_text(encoding="utf-8")):
        if kind != "text":
            continue
        line = re.sub(r"`[^`]*`", "", payload)
        for target in LINK.findall(line):
            if re.match(r"^[a-z][a-z0-9+.-]*:", target) or target.startswith("//"):
                continue
            base, _, frag = target.partition("#")
            dest = path if base == "" else (path.parent / base.replace("%20", " ")).resolve()
            if not dest.exists():
                errors.append(f"{rel(path)}:{n}: broken link -> {target}")
                continue
            if frag and dest.suffix == ".md" and dest.is_file() and frag not in headings_of(dest, cache):
                errors.append(f"{rel(path)}:{n}: no heading #{frag} in {rel(dest)}")


def cli_subcommands() -> set:
    names = set()
    for f in (ROOT / "python/context_compiler/cli.py", ROOT / "python/context_compiler/eval_cli.py",
              ROOT / "python/context_compiler/reconcile_cli.py", ROOT / "python/context_compiler/judge_cli.py"):
        if f.exists():
            names |= set(re.findall(r"add_parser\(\s*\"([a-z][a-z0-9-]*)\"", f.read_text(encoding="utf-8")))
    return names


def pyproject_scripts() -> set:
    text = (ROOT / "python/pyproject.toml").read_text(encoding="utf-8")
    m = re.search(r"\[project\.scripts\](.*?)(?:\n\[|\Z)", text, re.S)
    return set(re.findall(r"^([\w.-]+)\s*=", m.group(1), re.M)) if m else set()


def compose_services(path: Path) -> set:
    if not path.exists():
        return set()
    text = path.read_text(encoding="utf-8")
    m = re.search(r"^services:\n(.*?)(?=^\S)", text + "\nend:", re.S | re.M)
    return set(re.findall(r"^  ([\w-]+):\s*$", m.group(1), re.M)) if m else set()


def module_exists(mod: str) -> bool:
    parts = mod.split(".")
    for base in (ROOT / "python", ROOT):
        p = base.joinpath(*parts)
        if p.with_suffix(".py").exists() or (p / "__init__.py").exists():
            return True
    return False


def check_command(tokens: list, cwd: Path, where: str, errors: list, scripts: set, subs: set) -> Path:
    """Check one simple command. Returns the working directory after it."""
    if not tokens:
        return cwd
    # environment assignments before the command (FOO=bar cmd)
    while tokens and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", tokens[0]):
        tokens = tokens[1:]
    if not tokens or tokens[0].startswith("$"):
        return cwd
    cmd, args = tokens[0], tokens[1:]
    if cmd in scripts:
        if cmd in ("context-compiler", "agentqila"):
            first = next((a for a in args if not a.startswith("-")), None)
            if first is not None and first not in subs:
                errors.append(f"{where}: `context-compiler {first}` is not a subcommand in cli.py")
        return cwd
    if cmd not in ALLOWED_TOOLS:
        errors.append(f"{where}: `{cmd}` is not a command this repository provides (tag the block `planned` if it is not built yet)")
        return cwd
    if cmd == "cd":
        if args:
            # after a clone, `cd <clone dir>` means this repository's root
            dest = ROOT if args[0] in ("context-compiler", "agentqila") else (cwd / args[0]).resolve()
            if not dest.is_dir():
                errors.append(f"{where}: cd to a directory that does not exist: {args[0]}")
                return cwd
            return dest
        return cwd
    if cmd in ("python", "python3"):
        if "-m" in args:
            mod = args[args.index("-m") + 1] if args.index("-m") + 1 < len(args) else ""
            if mod not in ("venv", "pip", "pytest", "mkdocs") and mod and not module_exists(mod):
                errors.append(f"{where}: python -m {mod}: module not found in this repository")
        elif "-c" not in args:
            script = next((a for a in args if not a.startswith("-")), None)
            if script and script.endswith(".py") and not (cwd / script).exists():
                errors.append(f"{where}: script does not exist: {script} (from {rel(cwd) if cwd != ROOT else '.'})")
        return cwd
    if cmd in ("sh", "bash"):
        script = next((a for a in args if not a.startswith("-")), None)
        if script and not (cwd / script).exists():
            errors.append(f"{where}: script does not exist: {script}")
        return cwd
    if cmd == "cp":
        if args and not any(c in args[0] for c in "<>$*~") and not (cwd / args[0]).exists():
            errors.append(f"{where}: cp source does not exist: {args[0]}")
        return cwd
    if cmd == "docker" and args[:1] == ["compose"]:
        compose = "docker-compose.yml"
        rest = args[1:]
        for i, a in enumerate(rest):
            if a in ("-f", "--file") and i + 1 < len(rest):
                compose = rest[i + 1]
                if not (cwd / compose).exists():
                    errors.append(f"{where}: compose file does not exist: {compose}")
        services = compose_services(cwd / compose)
        if "up" in rest and services:
            tail = rest[rest.index("up") + 1:]
            skip = False
            for a in tail:
                if skip:
                    skip = False
                    continue
                if a in ("--scale", "-f", "--file", "--env-file"):
                    skip = True
                    continue
                if not a.startswith("-") and a not in services:
                    errors.append(f"{where}: `{a}` is not a service in {compose}")
        return cwd
    if cmd == "docker" and "-f" in args:
        f = args[args.index("-f") + 1] if args.index("-f") + 1 < len(args) else ""
        if f and not (cwd / f).exists():
            errors.append(f"{where}: Dockerfile does not exist: {f}")
        return cwd
    for a in args:
        if "/" in a and a.endswith(FILE_EXTS) and not any(c in a for c in "<>$*~:") and not a.startswith(("-", "http")):
            if not (cwd / a).exists():
                errors.append(f"{where}: file does not exist: {a}")
    return cwd


def check_shell_block(path: Path, n: int, lines: list, errors: list, scripts: set, subs: set) -> None:
    cwd = ROOT
    joined, buf = [], ""
    for raw in lines:
        line = raw.strip()
        if buf:
            line = buf + " " + line
            buf = ""
        if line.endswith("\\") or line.endswith("`"):
            buf = line[:-1].strip()
            continue
        joined.append(line)
    for line in joined:
        line = re.sub(r"^(\$|>|PS>)\s+", "", line)
        if not line or line.startswith("#") or line.startswith("$env:") or line.startswith("&"):
            continue
        sub = line.startswith("(") and line.endswith(")")
        local = cwd  # a subshell line works on a copy of the directory and leaves it unchanged
        for part in re.split(r"\s*(?:&&|;|\|\|)\s*", line.strip("()") if sub else line):
            part = re.split(r"\s+#\s", part.strip())[0]
            part = re.split(r"\s*\|\s*", part)[0]
            try:
                tokens = shlex.split(part, posix=True)
            except ValueError:
                tokens = part.split()
            local = check_command(tokens, local, f"{rel(path)}:{n}", errors, scripts, subs)
        if not sub:
            cwd = local


def check_blocks(path: Path, errors: list, scripts: set, subs: set) -> None:
    is_readme = path.name == "README.md" and path.parent == ROOT
    for kind, n, payload in split_blocks(path.read_text(encoding="utf-8")):
        if kind == "text":
            if is_readme and payload.startswith("# Detailed reference"):
                return  # the long-form notes below are not the quick start
            continue
        lang, info, body = payload
        if "planned" in info or "planned" in lang:
            if rel(path) != QUICK_START:
                errors.append(f"{rel(path)}:{n}: a `planned` block must live in {QUICK_START}, the one place for planned commands")
            continue
        if lang in SHELL_LANGS:
            check_shell_block(path, n, body, errors, scripts, subs)
        elif lang in ("python", "py"):
            for l in body:
                m = re.match(r"^\s*(?:from|import)\s+(context_compiler(?:\.[A-Za-z_][\w]*)*)", l)
                if m and not module_exists(m.group(1)):
                    errors.append(f"{rel(path)}:{n}: python imports a module that does not exist: {m.group(1)}")


def check_nav(errors: list) -> None:
    cfg = ROOT / "mkdocs.yml"
    if not cfg.exists():
        errors.append("mkdocs.yml is missing")
        return
    docs = ROOT / "docs-site" / "docs"
    listed = set(re.findall(r":\s+([\w./-]+\.md)\s*$", cfg.read_text(encoding="utf-8"), re.M))
    for page in sorted(listed):
        if not (docs / page).exists():
            errors.append(f"mkdocs.yml: nav names a missing page: {page}")
    for f in sorted(docs.rglob("*.md")):
        if f.relative_to(docs).as_posix() not in listed:
            errors.append(f"mkdocs.yml: {f.relative_to(docs).as_posix()} is not in the nav")


def run() -> list:
    errors: list = []
    scripts, subs, cache = pyproject_scripts(), cli_subcommands(), {}
    if not scripts or not subs:
        errors.append("could not read the pyproject scripts or the CLI subcommands; the command check would be empty")
    check_nav(errors)
    for f in doc_files():
        check_links(f, errors, cache)
        if f.name == "README.md" and f.parent == ROOT or "docs-site" in f.parts:
            check_blocks(f, errors, scripts, subs)
    return errors


def main() -> int:
    errors = run()
    for e in errors:
        print(e)
    print(f"docs lint: {'FAILED, ' + str(len(errors)) + ' problem(s)' if errors else 'ok'} ({len(doc_files())} files)")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
