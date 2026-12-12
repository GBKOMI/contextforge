# Author: gbkomi
# Project: contextforge
# License: MIT
"""contextforge - turn any Python project into a compact, LLM-ready ``context.md``.

Point it at a local folder or a GitHub URL and it builds a single Markdown file you can
paste straight into Claude or ChatGPT: project tree, key files ranked by importance,
signatures and docstrings pulled out with ``ast``, the most telling code snippets,
declared and detected dependencies, and a one-line summary per file.  The whole code
base is never dumped; a budget keeps the output small.

Examples:
    python contextforge.py .
    python contextforge.py ./myproj --budget 12k -o context.md
    python contextforge.py . --ask "how does authentication work?" --budget 8000
    python contextforge.py https://github.com/psf/requests --ask "where are retries handled?"
    python contextforge.py . --include "src/*" --exclude "tests,docs"

Offline by default: local analysis uses only the standard library and never touches the
network.  Only a GitHub URL triggers HTTP requests (api.github.com and
raw.githubusercontent.com, only for the files that are needed).  Python 3.8+.
"""
from __future__ import annotations

import argparse
import ast
import concurrent.futures
import fnmatch
import inspect
import json
import math
import os
import re
import sys
import textwrap
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from typing import Dict, Iterable, List, Optional, Sequence, Set, Tuple

__author__ = "gbkomi"
__version__ = "1.0.1"
__license__ = "MIT"
PROJECT = "contextforge"

ABOUT = """\
contextforge {ver}
  Turn any Python project into a compact, LLM-ready context.md

  Author : gbkomi
  License: MIT
  Usage  : contextforge.py <path | github-url> [--ask "question"] [--budget 24k] [-o context.md]
""".format(ver=__version__)

DEFAULT_EXCLUDE_DIRS = {
    ".git", ".hg", ".svn", "__pycache__", ".venv", "venv", "env", ".env", "node_modules", ".tox",
    ".nox", "build", "dist", ".mypy_cache", ".pytest_cache", ".ruff_cache", "site-packages",
    ".eggs", ".idea", ".vscode", ".ipynb_checkpoints", "htmlcov",
}
DEFAULT_EXCLUDE_PATTERNS = ["*_pb2.py", "*_pb2_grpc.py", "*.egg-info"]
MANIFEST_RE = re.compile(
    r"^(readme(\.[a-z]+)?|pyproject\.toml|requirements[\w.\-]*\.txt|setup\.cfg|setup\.py)$", re.I)
ENTRY_NAMES = {"main", "__main__", "app", "cli", "manage", "run", "server", "wsgi", "asgi", "bot"}
ROLE_HINTS = {
    "main": "entry point", "__main__": "module entry point", "cli": "command-line interface",
    "config": "configuration", "settings": "settings", "models": "data models", "utils": "utilities",
    "helpers": "helpers", "views": "views", "routes": "routes", "api": "API layer", "db": "database layer",
    "exceptions": "custom exceptions", "errors": "custom exceptions", "constants": "constants",
    "types": "type definitions", "setup": "packaging script", "conftest": "pytest fixtures",
    "manage": "Django management script", "__init__": "package init", "app": "application setup",
    "schemas": "schemas", "serializers": "serializers", "tasks": "background tasks", "client": "client",
}
STOPWORDS = set("""a an the and or of to in on for with without by from at as is are was were be been it its this that
these those how what why where when which who does do did can could should would will i we you they my our your
there here about into over under not no yes if then else use used using code file files project function functions
class classes work works working handle handled handles implement implemented implementation""".split()) | {
    "و", "در", "به", "از", "که", "این", "را", "با", "برای", "است", "هست", "چطور", "چگونه", "چرا", "کجا",
    "چه", "می", "کار", "کند", "یک", "آیا", "های", "ها", "آن", "هم", "یا", "تا", "بر", "کد", "فایل"}
_STDLIB = frozenset("""abc argparse array ast asyncio atexit base64 bisect builtins bz2 calendar cgi cmath cmd
codecs collections colorsys concurrent configparser contextlib contextvars copy csv ctypes curses dataclasses
datetime decimal difflib dis doctest email enum errno faulthandler fcntl filecmp fileinput fnmatch fractions ftplib
functools gc getopt getpass gettext glob graphlib grp gzip hashlib heapq hmac html http imaplib imp importlib
inspect io ipaddress itertools json keyword linecache locale logging lzma mailbox marshal math mimetypes mmap
multiprocessing netrc numbers operator os pathlib pdb pickle pkgutil platform plistlib poplib posixpath pprint
profile pstats pty pwd py_compile queue quopri random re readline reprlib resource sched secrets select selectors
shelve shlex shutil signal site smtplib sndhdr socket socketserver sqlite3 ssl stat statistics string stringprep
struct subprocess symtable sys sysconfig syslog tarfile telnetlib tempfile termios textwrap threading time timeit
tkinter token tokenize tomllib trace traceback tracemalloc tty turtle types typing unicodedata unittest urllib uuid
venv warnings wave weakref webbrowser winreg winsound wsgiref xml xmlrpc zipapp zipfile zipimport zlib zoneinfo
__future__ _thread nt posix""".split())
STDLIB = _STDLIB | frozenset(getattr(sys, "stdlib_module_names", ()))

_SECRET_PATTERNS = [
    re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{36,}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"),
    re.compile(r"\bsk-[A-Za-z0-9_\-]{20,}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_\-]{35}\b"),
    re.compile(r"\b[sr]k_live_[0-9a-zA-Z]{24,}\b"),
    re.compile(r"\b\d{8,10}:AA[A-Za-z0-9_-]{33}\b"),
]
_PRIVATE_KEY = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.S)
_GENERIC_SECRET = re.compile(
    r"""(?ix)(\b[\w.\-]*(?:password|passwd|secret|api[_-]?key|apikey|token)[\w.\-]*\s*[:=]\s*)(['"])([^'"\n]{8,})\2""")
_PLACEHOLDER = re.compile(r"(?i)your|example|change.?me|xxx|dummy|sample|placeholder|<|>|\{|\$|%s|todo|none|null")


# ------------------------------------------------------------------------------ data model


@dataclass
class SourceFile:
    """A file loaded from disk or GitHub (path is POSIX-style and relative to the project root)."""
    path: str
    text: str
    size: int = 0


@dataclass
class FuncInfo:
    """A function or method discovered through the AST."""
    name: str
    qualname: str
    signature: str
    doc: str
    line: int
    end: int
    complexity: int
    decorators: List[str]
    is_method: bool = False


@dataclass
class ClassInfo:
    """A class with its bases, docstring summary and methods."""
    name: str
    bases: List[str]
    doc: str
    line: int
    end: int
    decorators: List[str]
    methods: List[FuncInfo] = field(default_factory=list)


@dataclass
class ModuleInfo:
    """Everything contextforge knows about one Python file."""
    path: str
    module: str
    text: str
    lines: List[str]
    loc: int
    doc: str = ""
    classes: List[ClassInfo] = field(default_factory=list)
    functions: List[FuncInfo] = field(default_factory=list)
    constants: List[str] = field(default_factory=list)
    all_names: List[str] = field(default_factory=list)
    raw_imports: List[Tuple[str, List[str]]] = field(default_factory=list)
    internal: Set[str] = field(default_factory=set)
    imported_by: Set[str] = field(default_factory=set)
    third_party: Set[str] = field(default_factory=set)
    stdlib: Set[str] = field(default_factory=set)
    has_main: bool = False
    is_async: bool = False
    parse_error: str = ""
    fallback_outline: List[str] = field(default_factory=list)
    summary: str = ""
    importance: float = 0.0
    relevance: float = 0.0
    rank: float = 0.0
    why: str = ""
    max_level: int = 3
    f_path: Counter = field(default_factory=Counter)
    f_names: Counter = field(default_factory=Counter)
    f_doc: Counter = field(default_factory=Counter)
    f_body: Counter = field(default_factory=Counter)

    @property
    def stem(self) -> str:
        return self.path.rsplit("/", 1)[-1][:-3]

    @property
    def is_init(self) -> bool:
        return self.stem == "__init__"

    @property
    def is_test(self) -> bool:
        parts = self.path.split("/")
        name = parts[-1]
        return (any(p in ("tests", "test") for p in parts[:-1]) or name.startswith("test_")
                or name.endswith("_test.py") or name == "conftest.py")

    @property
    def depth(self) -> int:
        return self.path.count("/")

    @property
    def max_complexity(self) -> int:
        vals = [f.complexity for f in self.functions]
        for c in self.classes:
            vals.extend(f.complexity for f in c.methods)
        return max(vals) if vals else 0


# ------------------------------------------------------------------------------ small helpers


def est_tokens(text: str) -> int:
    """Rough token estimate (about 4 characters per token)."""
    return int(math.ceil(len(text) / 4.0))


def parse_budget(value: str) -> int:
    """Parse '8000', '8k', '1.5k', '30000c', '40kc' into a character budget (0 = unlimited)."""
    t = value.strip().lower().replace(",", "").replace("_", "")
    if t in ("0", "none", "unlimited", "inf", "off"):
        return 0
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*(k|m)?\s*(tokens|token|tok|t|chars|char|ch|c)?", t)
    if not m:
        raise ValueError("invalid --budget %r (examples: 8000, 12k, 40000c)" % value)
    num = float(m.group(1)) * {"k": 1000, "m": 1000000}.get(m.group(2) or "", 1)
    unit = m.group(3) or "t"
    chars = int(num) if unit.startswith("c") else int(num * 4)
    if chars < 2000:
        raise ValueError("--budget is too small (minimum is about 2000 characters / 500 tokens)")
    return chars


def entropy(s: str) -> float:
    if not s:
        return 0.0
    counts = Counter(s)
    n = len(s)
    return -sum(c / n * math.log2(c / n) for c in counts.values())


def redact_secrets(text: str) -> str:
    """Mask obvious credentials so they never end up in a prompt (line count is preserved)."""
    def block(m: "re.Match[str]") -> str:
        return "<REDACTED PRIVATE KEY>" + "\n" * m.group(0).count("\n")

    text = _PRIVATE_KEY.sub(block, text)
    for rx in _SECRET_PATTERNS:
        text = rx.sub("<REDACTED>", text)

    def generic(m: "re.Match[str]") -> str:
        value = m.group(3)
        if " " in value or _PLACEHOLDER.search(value) or entropy(value) < 3.0:
            return m.group(0)
        return m.group(1) + m.group(2) + "<REDACTED>" + m.group(2)

    return _GENERIC_SECRET.sub(generic, text)


def match_pattern(rel: str, pat: str) -> bool:
    """Glob match against the relative path, the file name, or any parent directory name."""
    pat = pat.strip().replace("\\", "/")
    if not pat:
        return False
    if pat.startswith("./"):
        pat = pat[2:]
    parts = rel.split("/")
    if pat.endswith("/"):
        d = pat.rstrip("/")
        return rel == d or rel.startswith(d + "/") or any(fnmatch.fnmatchcase(p, d) for p in parts[:-1])
    return (fnmatch.fnmatchcase(rel, pat) or fnmatch.fnmatchcase(parts[-1], pat)
            or fnmatch.fnmatchcase(rel, pat + "/*")
            or any(fnmatch.fnmatchcase(p, pat) for p in parts[:-1]))


def split_patterns(values: Optional[Sequence[str]]) -> List[str]:
    out: List[str] = []
    for v in values or []:
        out.extend(p.strip() for p in v.split(",") if p.strip())
    return out


def stem_word(w: str) -> str:
    for suf in ("ing", "ed", "es", "s"):
        if w.endswith(suf) and len(w) - len(suf) >= 3:
            return w[: -len(suf)]
    return w


def tokenize_text(s: str) -> List[str]:
    s = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", s)
    return [stem_word(w) for w in re.findall(r"[^\W_]+", s.lower(), re.U) if len(w) > 1]


def first_sentence(doc: str, limit: int = 140) -> str:
    doc = inspect.cleandoc(doc or "").strip()
    if not doc:
        return ""
    para = doc.split("\n\n")[0].replace("\n", " ")
    m = re.match(r"(.+?[.!?\u061f])(\s|$)", para)
    s = re.sub(r"\s+", " ", m.group(1) if m else para).strip()
    return s if len(s) <= limit else s[: limit - 1].rstrip() + "\u2026"


def shorten(s: str, limit: int) -> str:
    s = re.sub(r"\s+", " ", s).strip()
    return s if len(s) <= limit else s[: limit - 1].rstrip() + "\u2026"


def fence(lang: str, body: str) -> str:
    n = 3
    while "`" * n in body:
        n += 1
    ticks = "`" * n
    return "%s%s\n%s\n%s" % (ticks, lang, body.rstrip("\n"), ticks)


def clip_lines(lines: List[str], max_chars: int, note: str = "\u2026 (truncated)") -> List[str]:
    out, used = [], 0
    for i, ln in enumerate(lines):
        if used + len(ln) + 1 > max_chars:
            out.append(note)
            return out
        out.append(ln)
        used += len(ln) + 1
    return out


# ------------------------------------------------------------------------------ AST analysis


def expr_to_str(node: Optional[ast.AST]) -> str:
    if node is None:
        return ""
    if hasattr(ast, "unparse"):
        try:
            return ast.unparse(node)  # type: ignore[attr-defined]
        except Exception:
            pass
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return expr_to_str(node.value) + "." + node.attr
    if isinstance(node, ast.Constant):
        return repr(node.value)
    if isinstance(node, ast.Subscript):
        sl = getattr(node, "slice", None)
        sl = getattr(sl, "value", sl) if sl.__class__.__name__ == "Index" else sl
        return "%s[%s]" % (expr_to_str(node.value), expr_to_str(sl))
    if isinstance(node, (ast.Tuple, ast.List)):
        return ", ".join(expr_to_str(e) for e in node.elts)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
        return "%s | %s" % (expr_to_str(node.left), expr_to_str(node.right))
    if isinstance(node, ast.Call):
        return expr_to_str(node.func) + "(...)"
    return "..."


def _fmt_arg(arg: ast.arg, default: Optional[ast.AST]) -> str:
    out = arg.arg
    ann = expr_to_str(arg.annotation) if arg.annotation is not None else ""
    if ann:
        out += ": " + shorten(ann, 40)
    if default is not None:
        d = shorten(expr_to_str(default), 20)
        out += (" = " if ann else "=") + d
    return out


def format_signature(fn: ast.AST) -> str:
    a = fn.args  # type: ignore[attr-defined]
    pos = list(getattr(a, "posonlyargs", [])) + list(a.args)
    defaults: List[Optional[ast.AST]] = [None] * (len(pos) - len(a.defaults)) + list(a.defaults)
    parts: List[str] = []
    n_posonly = len(getattr(a, "posonlyargs", []))
    for i, (arg, d) in enumerate(zip(pos, defaults)):
        parts.append(_fmt_arg(arg, d))
        if n_posonly and i == n_posonly - 1:
            parts.append("/")
    if a.vararg:
        parts.append("*" + _fmt_arg(a.vararg, None))
    elif a.kwonlyargs:
        parts.append("*")
    for arg, d in zip(a.kwonlyargs, a.kw_defaults):
        parts.append(_fmt_arg(arg, d))
    if a.kwarg:
        parts.append("**" + _fmt_arg(a.kwarg, None))
    ret = " -> " + shorten(expr_to_str(fn.returns), 50) if getattr(fn, "returns", None) else ""  # type: ignore
    prefix = "async def " if isinstance(fn, ast.AsyncFunctionDef) else "def "
    args = ", ".join(parts)
    if len(args) > 110:
        args = ", ".join(parts[:4]) + ", \u2026"
    return "%s%s(%s)%s" % (prefix, fn.name, args, ret)  # type: ignore[attr-defined]


def complexity(fn: ast.AST) -> int:
    cc = 1
    stack = list(ast.iter_child_nodes(fn))
    skip = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)
    branch = (ast.If, ast.IfExp, ast.For, ast.AsyncFor, ast.While, ast.ExceptHandler, ast.Assert)
    while stack:
        n = stack.pop()
        if isinstance(n, skip):
            continue
        if isinstance(n, branch):
            cc += 1
        elif isinstance(n, ast.BoolOp):
            cc += len(n.values) - 1
        elif isinstance(n, ast.comprehension):
            cc += 1 + len(n.ifs)
        stack.extend(ast.iter_child_nodes(n))
    return cc


def deco_name(d: ast.AST) -> str:
    target = d.func if isinstance(d, ast.Call) else d
    return "@" + (expr_to_str(target) or "?")


def make_func(node: ast.AST, prefix: str, is_method: bool) -> FuncInfo:
    decos = [deco_name(d) for d in node.decorator_list]  # type: ignore[attr-defined]
    start = min([node.lineno] + [d.lineno for d in node.decorator_list])  # type: ignore[attr-defined]
    name = node.name  # type: ignore[attr-defined]
    return FuncInfo(
        name=name, qualname=(prefix + name), signature=format_signature(node),
        doc=first_sentence(ast.get_docstring(node) or "", 110), line=start,  # type: ignore[arg-type]
        end=getattr(node, "end_lineno", node.lineno) or node.lineno,  # type: ignore[attr-defined]
        complexity=complexity(node), decorators=decos, is_method=is_method)


def module_name_for(path: str, has_src_pkg: bool = False) -> str:
    p = path[:-3] if path.endswith(".py") else path
    if p.endswith("/__init__"):
        p = p[: -len("/__init__")]
    if p.startswith("src/") and not has_src_pkg:
        p = p[4:]
    return p.replace("/", ".")


def analyze_module(sf: SourceFile, module: str) -> ModuleInfo:
    """Parse one file with ``ast`` and collect classes, functions, imports and metadata."""
    lines = sf.text.splitlines()
    m = ModuleInfo(path=sf.path, module=module, text=sf.text, lines=lines,
                   loc=sum(1 for ln in lines if ln.strip()))
    try:
        import warnings
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            tree = ast.parse(sf.text, filename=sf.path)
    except (SyntaxError, ValueError, RecursionError, MemoryError) as exc:
        m.parse_error = type(exc).__name__
        rx = re.compile(r"^\s*(async\s+def|def|class)\s+\w+.*$")
        m.fallback_outline = [shorten(ln.rstrip(), 150) for ln in lines if rx.match(ln)][:40]
        return m
    m.doc = ast.get_docstring(tree) or ""
    is_init = sf.path.endswith("__init__.py")
    package = module if is_init else module.rpartition(".")[0]
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            m.functions.append(make_func(node, "", False))
        elif isinstance(node, ast.ClassDef):
            ci = ClassInfo(
                name=node.name, bases=[expr_to_str(b) for b in node.bases],
                doc=first_sentence(ast.get_docstring(node) or "", 110), line=node.lineno,
                end=getattr(node, "end_lineno", node.lineno) or node.lineno,
                decorators=[deco_name(d) for d in node.decorator_list])
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    ci.methods.append(make_func(item, node.name + ".", True))
            m.classes.append(ci)
        elif isinstance(node, ast.Assign):
            for t in node.targets:
                if isinstance(t, ast.Name):
                    if t.id == "__all__" and isinstance(node.value, (ast.List, ast.Tuple)):
                        m.all_names = [e.value for e in node.value.elts
                                       if isinstance(e, ast.Constant) and isinstance(e.value, str)]
                    elif t.id.isupper() and len(t.id) > 1:
                        m.constants.append(t.id)
        elif isinstance(node, ast.If):
            t = node.test
            if (isinstance(t, ast.Compare) and isinstance(t.left, ast.Name) and t.left.id == "__name__"):
                m.has_main = True
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                parts = a.name.split(".")
                m.raw_imports.append((parts[0], [".".join(parts[:i]) for i in range(len(parts), 0, -1)]))
        elif isinstance(node, ast.ImportFrom):
            level = node.level or 0
            base = node.module or ""
            top = base.split(".")[0] if (base and not level) else ""
            if level:
                pk = package.split(".") if package else []
                if level - 1 > len(pk):
                    continue
                root = ".".join(pk[: len(pk) - (level - 1)])
                base = (root + "." + base).strip(".") if base else root
            for a in node.names:
                cands = ([base + "." + a.name] if a.name != "*" else []) + (
                    [".".join(base.split(".")[:i]) for i in range(len(base.split(".")), 0, -1)] if base else [])
                if a.name != "*" or cands:
                    m.raw_imports.append((top, [c.strip(".") for c in cands if c.strip(".")]))
        elif isinstance(node, (ast.AsyncFunctionDef, ast.AsyncFor, ast.AsyncWith)):
            m.is_async = True
    return m


# ------------------------------------------------------------------------------ project model


def link_modules(mods: List[ModuleInfo]) -> None:
    """Resolve imports into internal / stdlib / third-party and build the reverse graph."""
    known = {m.module: m for m in mods}
    by_base: Dict[str, List[str]] = {}
    for m in mods:
        by_base.setdefault(m.module.rsplit(".", 1)[-1], []).append(m.module)
    own_tops = {m.module.split(".")[0] for m in mods}
    for m in mods:
        for top, cands in m.raw_imports:
            target = next((c for c in cands if c in known), None)
            if target is None and cands and "." not in cands[-1]:
                alias = by_base.get(cands[-1], [])
                if len(alias) == 1:
                    target = alias[0]
            if target is not None:
                if target != m.module:
                    m.internal.add(target)
                    known[target].imported_by.add(m.module)
            elif top and top not in own_tops:
                (m.stdlib if top in STDLIB else m.third_party).add(top)


def make_summary(m: ModuleInfo) -> str:
    if m.doc:
        return first_sentence(m.doc, 130)
    if m.parse_error:
        return "could not be parsed (%s); outline extracted with regex" % m.parse_error
    role = ROLE_HINTS.get(m.stem, "")
    bits = []
    if m.classes:
        names = [c.name for c in m.classes]
        bits.append("class%s %s" % ("es" if len(names) > 1 else "", ", ".join(names[:3]) +
                                     (" +%d" % (len(names) - 3) if len(names) > 3 else "")))
    pub = [f.name for f in m.functions if not f.name.startswith("_")]
    if pub:
        bits.append("function%s %s" % ("s" if len(pub) > 1 else "", ", ".join(pub[:3]) +
                                        (" +%d" % (len(pub) - 3) if len(pub) > 3 else "")))
    text = ("defines " + " and ".join(bits)) if bits else ("constants and imports only" if m.loc else "empty")
    if role:
        text = role.capitalize() + "; " + text
    else:
        text = text.capitalize()
    if m.has_main:
        text += "; runnable script"
    if "argparse" in m.stdlib or {"click", "typer"} & m.third_party:
        text += "; CLI"
    return shorten(text, 130)


def compute_importance(mods: List[ModuleInfo]) -> None:
    raw: Dict[str, float] = {}
    for m in mods:
        s = 0.0
        if m.has_main or m.stem in ENTRY_NAMES:
            s += 3.0
        s += min(len(m.imported_by), 8) * 0.8
        s += min(len(m.classes) * 1.0 + len(m.functions) * 0.4, 6.0)
        s += min(math.log1p(m.loc) / 2.0, 3.0)
        s += 0.5 if m.doc else 0.0
        if m.is_init:
            s += 1.0 if m.all_names else (-1.5 if m.loc < 5 else 0.0)
        if m.is_test:
            s -= 3.0
        if m.stem in ("setup", "conftest"):
            s -= 1.5
        s -= 0.25 * m.depth
        raw[m.path] = s
    lo, hi = min(raw.values()), max(raw.values())
    span = (hi - lo) or 1.0
    for m in mods:
        m.importance = (raw[m.path] - lo) / span


def parse_question(ask: str) -> Tuple[List[str], List[str]]:
    """Return (stemmed keywords, exact identifiers) from the user's question."""
    idents = [t for t in re.findall(r"[A-Za-z_][A-Za-z0-9_]{2,}", ask)
              if "_" in t or re.search(r"[a-z][A-Z]", t)]
    idents += re.findall(r"`([^`]+)`", ask)
    words = [w for w in tokenize_text(ask) if w not in STOPWORDS]
    for ident in idents:
        words.extend(w for w in tokenize_text(ident) if w not in STOPWORDS)
    seen: Set[str] = set()
    words = [w for w in words if not (w in seen or seen.add(w))]
    return words, sorted(set(idents))


def score_relevance(mods: List[ModuleInfo], ask: str) -> Dict[str, float]:
    """TF-IDF style relevance of each module to the question; returns the idf table."""
    words, idents = parse_question(ask)
    for m in mods:
        m.f_path = Counter(tokenize_text(m.path))
        for c in m.classes:
            m.f_names.update(tokenize_text(c.name))
            m.f_doc.update(tokenize_text(c.doc))
            for f in c.methods:
                m.f_names.update(tokenize_text(f.name))
                m.f_doc.update(tokenize_text(f.doc))
        for f in m.functions:
            m.f_names.update(tokenize_text(f.name))
            m.f_doc.update(tokenize_text(f.doc))
        m.f_doc.update(tokenize_text(m.doc))
        m.f_body = Counter(tokenize_text(m.text[:150000]))
    n = max(len(mods), 1)
    idf: Dict[str, float] = {}
    for w in words:
        df = sum(1 for m in mods if w in m.f_path or w in m.f_names or w in m.f_doc or w in m.f_body)
        idf[w] = math.log(1.0 + n / (1.0 + df))
    best = 0.0
    for m in mods:
        s = 0.0
        for w in words:
            part = 0.0
            if w in m.f_path:
                part += 3.0
            if m.f_names.get(w):
                part += 2.0 * (1 + math.log(m.f_names[w]))
            if m.f_doc.get(w):
                part += 1.0 * (1 + math.log(m.f_doc[w]))
            if m.f_body.get(w):
                part += 0.5 * (1 + math.log(m.f_body[w]))
            s += idf[w] * part
        s += 4.0 * sum(1 for i in idents if i in m.text)
        m.relevance = s
        best = max(best, s)
    for m in mods:
        m.relevance = m.relevance / best if best > 0 else 0.0
    return idf


def rank_modules(mods: List[ModuleInfo], ask: str) -> List[ModuleInfo]:
    for m in mods:
        m.rank = m.importance
        m.max_level = 3
        m.why = ""
    if ask:
        by_path = {m.module: m for m in mods}
        top = sorted(mods, key=lambda x: -x.relevance)[:5]
        for m in mods:
            m.rank = m.importance + m.relevance * 5.0
            if m.relevance >= 0.3:
                m.why = "matches the question (relevance %.2f)" % m.relevance
            else:
                m.max_level = 2
        for t in top:
            if t.relevance < 0.15:
                continue
            for dep in t.internal:
                d = by_path.get(dep)
                if d is not None and d.relevance < 0.3:
                    d.rank += 1.0
                    d.why = d.why or "dependency of `%s`" % t.path
            for caller in t.imported_by:
                c = by_path.get(caller)
                if c is not None and c.relevance < 0.3:
                    c.rank += 0.4
                    c.why = c.why or "uses `%s`" % t.path
    for m in mods:
        if m.loc < 3:
            m.max_level = 1
    return sorted(mods, key=lambda x: (-x.rank, x.path))


# ------------------------------------------------------------------------------ manifests


def parse_requirements(text: str) -> List[str]:
    out = []
    for ln in text.splitlines():
        ln = ln.split(" #")[0].strip()
        if not ln or ln.startswith(("#", "-", "git+", "http")):
            continue
        ln = ln.split(";")[0].strip()
        if ln:
            out.append(ln)
    return out


def parse_pyproject(text: str) -> dict:
    meta = {"name": "", "version": "", "description": "", "requires_python": "", "dependencies": [], "scripts": {}}
    try:
        import tomllib  # type: ignore[import-not-found]
        data = tomllib.loads(text)
        proj = data.get("project", {})
        poetry = data.get("tool", {}).get("poetry", {})
        meta["name"] = proj.get("name") or poetry.get("name", "")
        meta["version"] = proj.get("version") or poetry.get("version", "")
        meta["description"] = proj.get("description") or poetry.get("description", "")
        meta["requires_python"] = proj.get("requires-python", "")
        meta["dependencies"] = list(proj.get("dependencies", [])) or [
            k for k in poetry.get("dependencies", {}) if k.lower() != "python"]
        meta["scripts"] = dict(proj.get("scripts", {})) or dict(poetry.get("scripts", {}))
        return meta
    except Exception:
        pass
    section, in_deps = "", False
    for ln in text.splitlines():
        s = ln.strip()
        if s.startswith("[") and s.endswith("]"):
            section, in_deps = s.strip("[]"), False
            continue
        if section in ("project", "tool.poetry"):
            m = re.match(r'^(name|version|description|requires-python)\s*=\s*["\'](.*)["\']', s)
            if m:
                meta[m.group(1).replace("-", "_")] = m.group(2)
            if re.match(r"^dependencies\s*=\s*\[", s):
                in_deps = True
            if in_deps:
                meta["dependencies"].extend(re.findall(r'["\']([^"\']+)["\']', s.split("=", 1)[-1]))
                if "]" in s:
                    in_deps = False
        elif section == "tool.poetry.dependencies":
            m = re.match(r"^([A-Za-z0-9_.\-]+)\s*=", s)
            if m and m.group(1).lower() != "python":
                meta["dependencies"].append(m.group(1))
        elif section in ("project.scripts", "tool.poetry.scripts"):
            m = re.match(r'^([\w.\-]+)\s*=\s*["\'](.*)["\']', s)
            if m:
                meta["scripts"][m.group(1)] = m.group(2)
    return meta


def parse_setup_py(text: str) -> dict:
    meta = {"name": "", "dependencies": []}
    m = re.search(r"\bname\s*=\s*['\"]([^'\"]+)['\"]", text)
    if m:
        meta["name"] = m.group(1)
    m = re.search(r"install_requires\s*=\s*\[(.*?)\]", text, re.S)
    if m:
        meta["dependencies"] = re.findall(r"['\"]([^'\"]+)['\"]", m.group(1))
    return meta


def readme_excerpt(text: str, limit: int) -> str:
    keep: List[str] = []
    for ln in text.splitlines():
        s = ln.strip()
        if s.startswith(("[![", "![", "<img", "<p align", "<a ", "</", "<!--", "[//]", "<br", "<div", "<h1", "<picture")):
            continue
        s = re.sub(r"<[^>]+>", "", ln).rstrip()
        keep.append(s)
    body = re.sub(r"\n{3,}", "\n\n", "\n".join(keep)).strip()
    if len(body) <= limit:
        return body
    cut = body[:limit]
    para = cut.rfind("\n\n")
    return (cut[:para] if para > limit // 2 else cut.rstrip()) + "\n\u2026"


# ------------------------------------------------------------------------------ loading


def load_local(root_arg: str, includes: List[str], excludes: List[str], use_gitignore: bool,
               max_bytes: int, max_files: int, redact: bool = True
               ) -> Tuple[str, List[SourceFile], List[SourceFile], List[str]]:
    root = os.path.abspath(root_arg)
    notes: List[str] = []
    if not os.path.exists(root):
        raise FileNotFoundError("path not found: %s" % root_arg)
    single = os.path.isfile(root)
    if single:
        base, only = os.path.dirname(root), os.path.basename(root)
    else:
        base, only = root, ""
    ignore_pats: List[str] = []
    gi = os.path.join(base, ".gitignore")
    if use_gitignore and os.path.isfile(gi):
        try:
            with open(gi, encoding="utf-8", errors="replace") as fh:
                for ln in fh:
                    ln = ln.strip()
                    if ln and not ln.startswith(("#", "!")):
                        ignore_pats.append(ln.lstrip("/"))
        except OSError:
            pass
    all_ex = excludes + DEFAULT_EXCLUDE_PATTERNS
    py: List[SourceFile] = []
    manifests: List[SourceFile] = []

    def read(path: str) -> Optional[str]:
        try:
            if os.path.getsize(path) > max_bytes:
                return None
            with open(path, "rb") as fh:
                raw = fh.read()
        except OSError:
            return None
        if b"\x00" in raw[:4096]:
            return None
        return raw.decode("utf-8", errors="replace").lstrip("\ufeff")

    for dirpath, dirs, files in os.walk(base):
        rel_dir = os.path.relpath(dirpath, base).replace(os.sep, "/")
        rel_dir = "" if rel_dir == "." else rel_dir
        keep = []
        for d in sorted(dirs):
            rel = (rel_dir + "/" + d).lstrip("/")
            if d in DEFAULT_EXCLUDE_DIRS or d.endswith(".egg-info"):
                continue
            if any(match_pattern(rel + "/", p) for p in ignore_pats + excludes):
                continue
            keep.append(d)
        dirs[:] = keep
        for f in sorted(files):
            rel = (rel_dir + "/" + f).lstrip("/")
            if single and f != only:
                continue
            is_py = f.endswith(".py")
            if not is_py and not (rel_dir == "" and MANIFEST_RE.match(f)):
                continue
            if any(match_pattern(rel, p) for p in ignore_pats + all_ex) and not (not is_py and rel_dir == ""):
                continue
            if is_py:
                if includes and not any(match_pattern(rel, p) for p in includes):
                    continue
                text = read(os.path.join(dirpath, f))
                if text is None:
                    notes.append("skipped %s (too large or binary)" % rel)
                    continue
                py.append(SourceFile(rel, redact_secrets(text) if redact else text, len(text)))
            else:
                text = read(os.path.join(dirpath, f))
                if text is not None:
                    manifests.append(SourceFile(rel, text, len(text)))
    if len(py) > max_files:
        notes.append("limited to the first %d of %d Python files (--max-files)" % (max_files, len(py)))
        py = py[:max_files]
    label = os.path.basename(base) or base
    return label, py, manifests, notes


_GH_RE = re.compile(
    r"^(?:(?:https?://)?(?:www\.)?|git@)github\.com[/:]([^/\s]+)/([^/\s#?]+?)(?:\.git)?"
    r"(?:/(tree|blob)/([^?#]+?))?/?(?:[?#].*)?$")


def parse_github_url(url: str) -> Optional[Tuple[str, str, str, str]]:
    """Return (owner, repo, kind, rest) for a GitHub URL, or None if it is not one."""
    m = _GH_RE.match(url.strip())
    if not m:
        return None
    return m.group(1), m.group(2), m.group(3) or "", m.group(4) or ""


class GitHubError(RuntimeError):
    """Raised for any problem talking to GitHub (shown to the user without a traceback)."""


def http_get(url: str, token: str = "", timeout: int = 20, retries: int = 2, api: bool = False) -> bytes:
    headers = {"User-Agent": "contextforge/%s (by gbkomi)" % __version__}
    if api:
        headers["Accept"] = "application/vnd.github+json"
    if token:
        headers["Authorization"] = "Bearer " + token
    last: Optional[Exception] = None
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                raise GitHubError("not found (or private): %s" % url)
            if exc.code in (403, 429):
                raise GitHubError("GitHub rate limit or access denied (HTTP %d). Set GITHUB_TOKEN or use --token." % exc.code)
            last = exc
        except (urllib.error.URLError, OSError, TimeoutError) as exc:
            last = exc
        if attempt < retries:
            import time
            time.sleep(0.6 * (attempt + 1))
    raise GitHubError("network error while fetching %s: %s" % (url, last))


def load_github(parsed: Tuple[str, str, str, str], ref_arg: str, token: str, includes: List[str],
                excludes: List[str], max_bytes: int, max_files: int,
                ask: str, redact: bool = True
                ) -> Tuple[str, List[SourceFile], List[SourceFile], List[str], str]:
    """Download only what is needed: one tree listing, manifests, and the best-ranked .py files."""
    owner, repo, kind, rest = parsed
    notes: List[str] = []
    segs = [s for s in rest.split("/") if s]
    candidates: List[Tuple[str, str]] = []
    if ref_arg:
        candidates.append((ref_arg, rest if not segs else "/".join(segs)))
    elif segs:
        for i in range(1, min(3, len(segs)) + 1):
            candidates.append(("/".join(segs[:i]), "/".join(segs[i:])))
    else:
        candidates.append(("HEAD", ""))
    tree = None
    ref, sub = candidates[0]
    last_err: Optional[Exception] = None
    for ref, sub in candidates:
        api = "https://api.github.com/repos/%s/%s/git/trees/%s?recursive=1" % (
            owner, repo, urllib.parse.quote(ref, safe=""))
        try:
            tree = json.loads(http_get(api, token, api=True).decode("utf-8"))
            break
        except GitHubError as exc:
            last_err = exc
            if "rate limit" in str(exc):
                raise
    if tree is None:
        raise GitHubError(str(last_err) if last_err else "could not read repository tree")
    if tree.get("truncated"):
        notes.append("GitHub truncated the file listing; very large repository")
    prefix = sub.strip("/")
    if kind == "blob":
        prefix = prefix.rsplit("/", 1)[0] if "/" in prefix else ""
    entries = []
    for e in tree.get("tree", []):
        if e.get("type") != "blob":
            continue
        path = e["path"]
        if sub and kind != "blob" and not (path == sub or path.startswith(sub.strip("/") + "/")):
            continue
        if kind == "blob" and path != sub:
            continue
        rel = path[len(prefix) + 1:] if prefix and path.startswith(prefix + "/") else path
        entries.append((path, rel, int(e.get("size", 0))))
    all_ex = excludes + DEFAULT_EXCLUDE_PATTERNS
    py_entries, man_entries = [], []
    for path, rel, size in entries:
        parts = rel.split("/")
        if any(p in DEFAULT_EXCLUDE_DIRS or p.endswith(".egg-info") for p in parts[:-1]):
            continue
        if rel.endswith(".py"):
            if size > max_bytes or any(match_pattern(rel, p) for p in all_ex):
                continue
            if includes and not any(match_pattern(rel, p) for p in includes):
                continue
            py_entries.append((path, rel, size))
        elif len(parts) == 1 and MANIFEST_RE.match(parts[0]) and size <= max_bytes:
            man_entries.append((path, rel, size))
    words, _ = parse_question(ask) if ask else ([], [])

    def pre_score(item: Tuple[str, str, int]) -> float:
        rel = item[1]
        stem = rel.rsplit("/", 1)[-1][:-3]
        s = -0.4 * rel.count("/")
        s += 3.0 if stem in ENTRY_NAMES else 0.0
        s += 1.0 if stem == "__init__" and item[2] > 200 else 0.0
        s -= 3.0 if re.search(r"(^|/)(tests?|docs?|examples?)/|test_|_test\.py|conftest", rel) else 0.0
        s += min(math.log1p(item[2]) / 3.0, 2.5)
        toks = set(tokenize_text(rel))
        s += 4.0 * sum(1 for w in words if w in toks)
        return s

    py_entries.sort(key=lambda it: -pre_score(it))
    if len(py_entries) > max_files:
        notes.append("downloaded the %d most promising of %d Python files (--max-files)" % (max_files, len(py_entries)))
        py_entries = py_entries[:max_files]

    def fetch(item: Tuple[str, str, int]) -> Optional[SourceFile]:
        url = "https://raw.githubusercontent.com/%s/%s/%s/%s" % (
            owner, repo, urllib.parse.quote(ref, safe="/"), urllib.parse.quote(item[0], safe="/"))
        try:
            raw = http_get(url, token)
        except GitHubError as exc:
            notes.append("could not download %s (%s)" % (item[1], shorten(str(exc), 60)))
            return None
        text = raw.decode("utf-8", errors="replace").lstrip("\ufeff")
        if item[1].endswith(".py") and redact:
            text = redact_secrets(text)
        return SourceFile(item[1], text, len(raw))

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        got = list(pool.map(fetch, man_entries + py_entries))
    manifests = [g for g in got[: len(man_entries)] if g]
    py = sorted((g for g in got[len(man_entries):] if g), key=lambda s: s.path)
    return repo, py, manifests, notes, "https://github.com/%s/%s" % (owner, repo) + (
        "/tree/%s/%s" % (ref, sub) if sub or ref != "HEAD" else "")


# ------------------------------------------------------------------------------ rendering


def render_tree(paths: List[str], notes: Dict[str, str], max_per_dir: int = 14) -> List[str]:
    """Render a compact directory tree (single-child directories are collapsed)."""
    root: dict = {}
    for p in sorted(paths):
        node = root
        parts = p.split("/")
        for part in parts[:-1]:
            node = node.setdefault(part + "/", {})
        node[parts[-1]] = None
    lines: List[str] = []

    def walk(node: dict, prefix: str, base: str) -> None:
        dirs = sorted(k for k, v in node.items() if v is not None)
        files = sorted(k for k, v in node.items() if v is None)
        shown_files = files[:max_per_dir]
        entries: List[Tuple[str, Optional[dict], str]] = []
        for d in dirs:
            sub, name = node[d], d
            while len(sub) == 1 and next(iter(sub.values())) is not None:
                k = next(iter(sub))
                name += k
                sub = sub[k]
            entries.append((name, sub, base + name))
        for f in shown_files:
            entries.append((f, None, base + f))
        extra = len(files) - len(shown_files)
        total = len(entries) + (1 if extra > 0 else 0)
        for i, (name, sub, full) in enumerate(entries):
            last = i == total - 1
            note = notes.get(full, "") if sub is None else ""
            lines.append("%s%s%s%s" % (prefix, "\u2514\u2500\u2500 " if last else "\u251c\u2500\u2500 ", name,
                                       ("  # " + note) if note else ""))
            if sub is not None:
                walk(sub, prefix + ("    " if last else "\u2502   "), full)
        if extra > 0:
            lines.append("%s\u2514\u2500\u2500 \u2026 +%d more files" % (prefix, extra))

    walk(root, "", "")
    return lines


def outline(m: ModuleInfo, max_methods: int = 14, max_funcs: int = 25) -> str:
    if m.parse_error:
        return "\n".join(m.fallback_outline) or "# (no definitions found)"
    out: List[str] = []
    if m.constants:
        out.append("# constants: " + ", ".join(m.constants[:8]) + (" \u2026" if len(m.constants) > 8 else ""))
    for c in m.classes:
        for d in c.decorators[:2]:
            out.append(d)
        bases = "(%s)" % ", ".join(c.bases) if c.bases else ""
        out.append(shorten("class %s%s:%s" % (c.name, bases, "  # " + c.doc if c.doc else ""), 170))
        meths = [f for f in c.methods if not f.name.startswith("_") or f.name in ("__init__", "__call__")]
        for f in meths[:max_methods]:
            tags = " ".join(f.decorators[:2])
            doc = ("  # " + (tags + " | " if tags else "") + f.doc) if (f.doc or tags) else ""
            out.append(shorten("    %s: ..." % f.signature, 150) + doc[:80])
        if len(meths) > max_methods:
            out.append("    # \u2026 +%d more methods" % (len(meths) - max_methods))
    funcs = [f for f in m.functions if not f.name.startswith("_")] or m.functions
    for f in funcs[:max_funcs]:
        tags = " ".join(f.decorators[:2])
        doc = ("  # " + (tags + " | " if tags else "") + f.doc) if (f.doc or tags) else ""
        out.append(shorten("%s: ..." % f.signature, 150) + doc[:80])
    if len(funcs) > max_funcs:
        out.append("# \u2026 +%d more functions" % (len(funcs) - max_funcs))
    return "\n".join(out) or "# (no classes or functions)"


def key_code(m: ModuleInfo, cap: int, idf: Dict[str, float], words: List[str], full_if_loc: int) -> str:
    """Pick the most informative code: the whole file if it is small, else top-scoring definitions."""
    if m.loc <= full_if_loc and len(m.text) <= cap:
        return m.text.rstrip("\n")
    units: List[Tuple[float, str, int, int, bool]] = []
    for f in m.functions:
        units.append((0.0, f.qualname, f.line, f.end, False))
    for c in m.classes:
        if c.end - c.line <= 25:
            units.append((0.3, c.name, c.line, c.end, True))
        for f in c.methods:
            units.append((0.0, f.qualname, f.line, f.end, False))
    lookup = {f.qualname: f for f in m.functions}
    for c in m.classes:
        lookup.update({f.qualname: f for f in c.methods})
    scored = []
    for base, name, start, end, is_class in units:
        f = lookup.get(name)
        size = end - start + 1
        s = base
        if not name.rsplit(".", 1)[-1].startswith("_") or name.endswith("__init__"):
            s += 1.0
        if f is not None:
            s += (0.5 if f.doc else 0.0) + min(f.complexity / 5.0, 2.0)
        s += min(size / 40.0, 1.0) if size >= 4 else -1.0
        if words:
            seg = set(tokenize_text("\n".join(m.lines[start - 1:end])) + tokenize_text(name))
            s += 4.0 * sum(idf.get(w, 0.0) for w in words if w in seg)
        scored.append((s, name, start, end))
    scored.sort(key=lambda x: (-x[0], x[2]))
    chosen, used = [], 0
    for s, name, start, end in scored:
        body = m.lines[start - 1:end]
        if len(body) > 40:
            body = body[:40] + ["    # \u2026 (+%d more lines)" % (len(body) - 40)]
        snippet = "# %s:%d  %s\n%s" % (m.path, start, name, textwrap.dedent("\n".join(body)))
        if used + len(snippet) + 2 > cap:
            continue
        chosen.append((start, snippet))
        used += len(snippet) + 2
    chosen.sort()
    return "\n\n".join(s for _, s in chosen)


@dataclass
class Ctx:
    """Rendering context shared by all file blocks."""
    ask: str
    idf: Dict[str, float]
    words: List[str]
    l3_cap: int
    cache: Dict[Tuple[str, int], str] = field(default_factory=dict)


def render_block(m: ModuleInfo, level: int, ctx: Ctx) -> str:
    key = (m.path, level)
    if key in ctx.cache:
        return ctx.cache[key]
    if level <= 1:
        text = "- `%s` \u2014 %s (%d LOC)\n" % (m.path, shorten(m.summary, 110), m.loc)
    else:
        meta = ["%d LOC" % m.loc]
        if m.classes:
            meta.append("%d classes" % len(m.classes))
        if m.functions:
            meta.append("%d functions" % len(m.functions))
        if m.max_complexity > 1:
            meta.append("max complexity %d" % m.max_complexity)
        if m.imported_by:
            meta.append("imported by %d" % len(m.imported_by))
        lines = ["### `%s` \u2014 %s" % (m.path, m.summary), "*%s*" % " \u00b7 ".join(meta)]
        if m.why:
            lines.append("*Selected: %s*" % m.why)
        deps = []
        if m.internal:
            deps.append("internal " + ", ".join("`%s`" % d for d in sorted(m.internal)[:6]))
        ext = sorted(m.third_party)
        if ext:
            deps.append("external " + ", ".join("`%s`" % d for d in ext[:6]))
        if deps:
            lines.append("Uses: " + "; ".join(deps))
        lines += ["", fence("python", outline(m))]
        if level >= 3 and not m.parse_error:
            full = 150 if m.relevance >= 0.5 else 60
            code = key_code(m, ctx.l3_cap, ctx.idf, ctx.words, full)
            if code.strip():
                whole = code == m.text.rstrip("\n")
                lines += ["", "**%s**" % ("Full source" if whole else "Key code"), fence("python", code)]
        text = "\n".join(lines) + "\n"
    ctx.cache[key] = text
    return text


def plan_levels(ranked: List[ModuleInfo], remaining: int, ctx: Ctx) -> Dict[str, int]:
    """Greedy budget allocation: summaries for many files, outlines and key code for the best."""
    level: Dict[str, int] = {}
    used = 0
    l1_budget = remaining * 0.30
    for m in ranked:
        c = len(render_block(m, 1, ctx))
        if (used + c > l1_budget and len(level) >= 4) or used + c > remaining:
            break
        level[m.path] = 1
        used += c
    passes = [(2, 5), (3, 3), (2, 0), (3, 10), (3, 30)]
    for target, limit in passes:
        pool = [m for m in ranked if m.path in level]
        for m in (pool[:limit] if limit else pool):
            cur = level[m.path]
            if cur >= target or m.max_level < target:
                continue
            delta = len(render_block(m, target, ctx)) - len(render_block(m, cur, ctx))
            if used + delta <= remaining:
                level[m.path] = target
                used += delta
    for m in ranked:
        if m.path not in level:
            c = len(render_block(m, 1, ctx))
            if used + c <= remaining:
                level[m.path] = 1
                used += c
    return level


def build_context(label: str, source: str, py: List[SourceFile], manifests: List[SourceFile],
                  notes: List[str], ask: str, budget: int) -> Tuple[str, dict]:
    """Assemble the final Markdown document within the character budget."""
    has_src_pkg = any(f.path == "src/__init__.py" for f in py)
    mods = [analyze_module(f, module_name_for(f.path, has_src_pkg)) for f in py]
    link_modules(mods)
    for m in mods:
        m.summary = make_summary(m)
    compute_importance(mods)
    idf: Dict[str, float] = {}
    words: List[str] = []
    if ask:
        idf = score_relevance(mods, ask)
        words = list(idf)
    ranked = rank_modules(mods, ask)
    B = budget or 4_000_000

    # manifests
    meta: dict = {}
    declared: List[str] = []
    readme = ""
    req_files: List[str] = []
    for mf in manifests:
        low = mf.path.lower()
        if low.startswith("readme") and not readme:
            readme = mf.text
        elif low == "pyproject.toml":
            meta = parse_pyproject(mf.text)
            declared += meta.get("dependencies", [])
        elif low.startswith("requirements"):
            declared += parse_requirements(mf.text)
            req_files.append(mf.path)
        elif low == "setup.py":
            sp = parse_setup_py(mf.text)
            meta.setdefault("name", sp["name"]) if not meta.get("name") else None
            declared += sp["dependencies"]
    seen_d: Set[str] = set()
    declared = [d for d in declared if not (d.lower() in seen_d or seen_d.add(d.lower()))]
    name = meta.get("name") or label

    total_loc = sum(m.loc for m in mods)
    rank_pos = {m.path: i for i, m in enumerate(ranked)}
    tree_notes: Dict[str, str] = {}
    for m in ranked[:30]:
        if m.summary and not m.is_test and not (m.is_init and m.loc < 5):
            tag = "[relevant] " if (ask and m.relevance >= 0.3) else ""
            tree_notes[m.path] = shorten(tag + m.summary, 56)
    if ask:
        for m in mods:
            if m.relevance >= 0.3 and m.path not in tree_notes:
                tree_notes[m.path] = "[relevant]"
    all_paths = [f.path for f in py] + [f.path for f in manifests]

    # header
    header = ["# %s \u2014 project context" % name, "",
              "> Generated by **contextforge** v%s (by gbkomi) \u00b7 %s \u00b7 source: `%s` \u00b7 %d Python files \u00b7 %s LOC"
              % (__version__, datetime.now().strftime("%Y-%m-%d"), source, len(mods), format(total_loc, ",")),
              ">",
              "> Condensed view for an AI assistant: structure, signatures and key code only. Ask for any file in full if needed."]
    if ask:
        header += [">", "> Focus: files were ranked by relevance to the question at the end."]
    header_txt = "\n".join(header) + "\n"

    # overview
    ov: List[str] = ["## Overview", ""]
    facts = []
    if meta.get("description"):
        facts.append("**Description:** " + meta["description"])
    if meta.get("version"):
        facts.append("**Version:** " + meta["version"])
    if meta.get("requires_python"):
        facts.append("**Python:** " + meta["requires_python"])
    if meta.get("scripts"):
        facts.append("**Console scripts:** " + ", ".join("`%s` \u2192 `%s`" % kv for kv in list(meta["scripts"].items())[:5]))
    ov += ["- " + f for f in facts]
    if readme:
        ov += ["", readme_excerpt(readme, max(400, int(B * 0.10)))]
    if len(ov) == 2:
        ov.append("_No README or project metadata found._")
    overview_txt = "\n".join(clip_lines(ov, max(600, int(B * 0.14)))) + "\n"

    # tree
    tree_lines = render_tree(all_paths, tree_notes)
    tree_lines = clip_lines(tree_lines, max(800, int(B * 0.22)), "\u2026 (tree truncated)")
    tree_txt = "## Project structure\n\n" + fence("text", "\n".join(tree_lines)) + "\n"

    # dependencies
    ext_count: Counter = Counter()
    std_count: Counter = Counter()
    for m in mods:
        ext_count.update(m.third_party)
        std_count.update(m.stdlib)
    dep: List[str] = ["## Dependencies", ""]
    if declared:
        dep.append("- **Declared:** " + ", ".join("`%s`" % d for d in declared[:25]) +
                   (" \u2026" if len(declared) > 25 else ""))
    if ext_count:
        dep.append("- **Third-party imports (files using):** " +
                   ", ".join("`%s` (%d)" % kv for kv in ext_count.most_common(15)))
    if std_count:
        dep.append("- **Standard library (top):** " + ", ".join("`%s`" % k for k, _ in std_count.most_common(10)))
    if len(dep) == 2:
        dep.append("_No dependencies detected._")
    dep_txt = "\n".join(clip_lines(dep, max(500, int(B * 0.10)))) + "\n"

    # architecture
    arch: List[str] = ["## Architecture", ""]
    entries = [m for m in mods if (m.has_main or m.stem in ("__main__", "main", "cli", "app", "manage")) and not m.is_test]
    if entries:
        arch.append("- **Entry points:** " + ", ".join("`%s`" % m.path for m in entries[:6]))
    hubs = sorted((m for m in mods if m.imported_by), key=lambda x: -len(x.imported_by))[:6]
    if hubs:
        arch.append("- **Most depended-on:** " + ", ".join("`%s` (%d)" % (m.path, len(m.imported_by)) for m in hubs))
    edges = []
    for m in ranked[:8]:
        if m.internal:
            edges.append("`%s` \u2192 %s" % (m.path, ", ".join("`%s`" % d for d in sorted(m.internal)[:5])))
    if edges:
        arch += ["- **Key imports:**"] + ["  - " + e for e in edges]
    arch_txt = ("\n".join(clip_lines(arch, max(500, int(B * 0.10)))) + "\n") if len(arch) > 2 else ""

    question_txt = ("## Question\n\n%s\n" % ask.strip()) if ask else ""
    note_lines = [n for n in notes][:6]
    notes_txt = ("## Notes\n\n" + "\n".join("- " + n for n in note_lines) + "\n") if note_lines else ""

    base = "\n".join(p for p in (header_txt, overview_txt, tree_txt, dep_txt, arch_txt) if p)
    reserve = len(question_txt) + len(notes_txt) + 420
    remaining = B - len(base) - reserve - 40
    if budget and remaining < 300:
        remaining = 300
    ctx = Ctx(ask=ask, idf=idf, words=words, l3_cap=max(1500, min(6000, B // 8)))
    levels = plan_levels(ranked, remaining, ctx) if remaining > 0 else {}
    detailed = [m for m in ranked if levels.get(m.path, 0) >= 2]
    short = [m for m in ranked if levels.get(m.path) == 1]
    omitted = [m for m in ranked if m.path not in levels]

    parts = [base]
    if ask and ranked and ranked[0].relevance == 0:
        parts.append("> No file matched the question strongly; showing the most important files instead.\n")
    if detailed:
        parts.append("## Key files\n\n" + "\n".join(render_block(m, levels[m.path], ctx) for m in detailed))
    if short:
        parts.append("## Other files\n\n" + "".join(render_block(m, 1, ctx) for m in short))
    if omitted:
        parts.append("## Omitted\n\n%d more Python files were left out to respect the budget (e.g. %s). "
                     "Raise `--budget` or narrow with `--include`." % (
                         len(omitted), ", ".join("`%s`" % m.path for m in omitted[:4])) + "\n")
    if notes_txt:
        parts.append(notes_txt)
    if question_txt:
        parts.append(question_txt)
    out = "\n".join(p.rstrip("\n") + "\n" for p in parts if p)
    if budget and len(out) > budget:  # last-resort guard; planning should already prevent this
        out = out[: budget - 40].rstrip() + "\n\n\u2026 (truncated to budget)\n"
    stats = {"files": len(mods), "detailed": len(detailed), "summarized": len(short), "omitted": len(omitted),
             "tokens": est_tokens(out), "chars": len(out)}
    return out, stats


# ------------------------------------------------------------------------------ CLI


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="contextforge",
        description="contextforge by gbkomi: turn a Python project (local folder or GitHub URL) into a compact, "
                    "paste-ready context.md for Claude or ChatGPT.",
        epilog="Created by gbkomi \u00b7 MIT License \u00b7 run with --about for details",
        formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("source", nargs="?", default=".", help="local path or GitHub URL (default: current directory)")
    p.add_argument("-a", "--ask", metavar="QUESTION", default="",
                   help="select only the files relevant to this question")
    p.add_argument("-b", "--budget", default="24k", metavar="SIZE",
                   help="output size limit: tokens (8000, 12k) or characters (40000c); 0 = unlimited (default: 24k)")
    p.add_argument("-i", "--include", action="append", metavar="GLOB",
                   help="only analyze Python files matching GLOB (repeatable or comma-separated)")
    p.add_argument("-x", "--exclude", action="append", metavar="GLOB",
                   help="skip paths matching GLOB (repeatable or comma-separated)")
    p.add_argument("-o", "--output", metavar="FILE", help="write to FILE instead of stdout")
    p.add_argument("--ref", default="", help="GitHub branch, tag or commit (default: default branch)")
    p.add_argument("--token", default=os.environ.get("GITHUB_TOKEN", ""),
                   help="GitHub token for rate limits/private repos (default: $GITHUB_TOKEN)")
    p.add_argument("--max-files", type=int, default=0, help="max Python files to read (default: 2000 local, 150 GitHub)")
    p.add_argument("--max-file-kb", type=int, default=300, help="skip files larger than this (default: 300)")
    p.add_argument("--no-gitignore", action="store_true", help="do not honor the project's .gitignore")
    p.add_argument("--no-redact", action="store_true", help="do not mask secrets found in source files")
    p.add_argument("-q", "--quiet", action="store_true", help="no statistics on stderr")
    p.add_argument("--about", action="store_true", help="show author and license, then exit")
    p.add_argument("--version", action="version", version="contextforge %s by gbkomi" % __version__)
    return p


def main(argv: Optional[Sequence[str]] = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
        except (AttributeError, ValueError):
            pass
    args = build_parser().parse_args(argv)
    if args.about:
        print(ABOUT)
        return 0
    try:
        budget = parse_budget(args.budget)
    except ValueError as exc:
        print("contextforge: %s" % exc, file=sys.stderr)
        return 2
    includes, excludes = split_patterns(args.include), split_patterns(args.exclude)
    max_bytes = args.max_file_kb * 1024
    redact = not args.no_redact
    try:
        gh = parse_github_url(args.source)
        if gh:
            max_files = args.max_files or 150
            label, py, manifests, notes, source = load_github(
                gh, args.ref, args.token, includes, excludes, max_bytes, max_files, args.ask, redact)
        else:
            max_files = args.max_files or 2000
            label, py, manifests, notes = load_local(
                args.source, includes, excludes, not args.no_gitignore, max_bytes, max_files, redact)
            source = os.path.abspath(args.source)
            source = os.path.basename(source) or source
    except (GitHubError, FileNotFoundError) as exc:
        print("contextforge: %s" % exc, file=sys.stderr)
        return 2
    if not py:
        print("contextforge: no Python files found (check the path and --include/--exclude)", file=sys.stderr)
        return 1
    out, stats = build_context(label, source, py, manifests, notes, args.ask, budget)
    if args.output:
        with open(args.output, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(out)
    else:
        sys.stdout.write(out)
    if not args.quiet:
        print("contextforge: %d files analyzed (%d detailed, %d summarized, %d omitted) \u00b7 ~%s tokens%s"
              % (stats["files"], stats["detailed"], stats["summarized"], stats["omitted"],
                 format(stats["tokens"], ","), " \u00b7 wrote %s" % args.output if args.output else ""),
              file=sys.stderr)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
    except BrokenPipeError:
        sys.exit(0)