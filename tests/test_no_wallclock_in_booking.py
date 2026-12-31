"""AST guard: wall-clock calls on booking paths must be allowlisted.

Parses (does not import) every ``.py`` under ``src/portfolio/``,
``src/live/live_runner.py`` and ``src/scorecard/``. Flags calls to
``datetime.now``, ``datetime.today``, ``datetime.utcnow``, ``time.time``
and ``date.today``, including import aliases.

Allowlist keys are ``(relative path, enclosing function qualname, call
text)`` so an unrelated line shift does not break the list. A new call
fails with the file:line and how to allowlist it. Sites that stamp trade
or fill times stay listed with status ``pending-fix (unfiled)`` and
are printed rather than failed. A second test rejects stale allowlist
entries.
"""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# (relative path, enclosing qualname, normalised call text) -> reason.
# status "pending-fix (unfiled)" is printed, not failed.
ALLOWLIST: dict[tuple[str, str, str], dict[str, str]] = {
    (
        "src/live/live_runner.py",
        "_taipei_now",
        "datetime.now(_TZ_TAIPEI)",
    ): {"reason": "scheduling now: Taipei clock for session and tick-age checks"},
    (
        "src/live/live_runner.py",
        "LiveRunner.__init__",
        "datetime.now()",
    ): {"reason": "heartbeat: process started_at stamp"},
    (
        "src/live/live_runner.py",
        "LiveRunner.check_tick_exit",
        "datetime.now(_TZ_TAIPEI)",
    ): {
        "reason": "TRADE_CLOSE log_bar dt stamps the wall clock",
        "status": "pending-fix (unfiled)",
    },
    (
        "src/live/live_runner.py",
        "LiveRunner._process_aggregated_bar",
        "datetime.now(_TZ_TAIPEI)",
    ): {
        "reason": "GUI fill_dt stamps entry/exit from the wall clock when now is omitted",
        "status": "pending-fix (unfiled)",
    },
    (
        "src/live/live_runner.py",
        "LiveRunner._entry_fill_price",
        "datetime.now(_TZ_TAIPEI)",
    ): {"reason": "scheduling now: tick-age window for the next-open fallback"},
    (
        "src/live/live_runner.py",
        "LiveRunner._log_decision",
        "datetime.now()",
    ): {"reason": "logging: decisions.csv wall-clock column"},
    (
        "src/live/live_runner.py",
        "LiveRunner._log_strategy_check",
        "datetime.now()",
    ): {"reason": "logging: CHECK row timestamp"},
    (
        "src/live/live_runner.py",
        "LiveRunner.log_blocked_signal",
        "datetime.now(_TZ_TAIPEI)",
    ): {"reason": "logging: bar_dt fallback when no aggregated bar exists"},
    (
        "src/live/live_runner.py",
        "LiveRunner.log_blocked_signal",
        "datetime.now()",
    ): {"reason": "logging: SIGNAL_BLOCKED decisions.csv timestamp"},
    (
        "src/live/live_runner.py",
        "LiveRunner.force_close_position",
        "datetime.now(_TZ_TAIPEI)",
    ): {"reason": "manual stop / news flatten exit stamp when now is omitted"},
    (
        "src/live/live_runner.py",
        "LiveRunner._base_session_data",
        "datetime.now()",
    ): {"reason": "saved_at: session.json persist stamp"},
    (
        "src/portfolio/coordinator.py",
        "_now_tpe",
        "datetime.now(_TZ_TPE)",
    ): {"reason": "scheduling now: coordinator Taipei clock helper"},
    (
        "src/portfolio/coordinator.py",
        "PortfolioCoordinator._send_to_executor",
        "datetime.now(_TZ_TPE)",
    ): {"reason": "logging: executor sent_at / ack_at stamps"},
    (
        "src/scorecard/build.py",
        "_tpe",
        "datetime.now(TZ_TPE)",
    ): {"reason": "scheduling now: scorecard Taipei clock helper"},
    (
        "src/scorecard/context.py",
        "_now_tpe",
        "datetime.now(_TZ_TPE)",
    ): {"reason": "scheduling now: scorecard context Taipei clock helper"},
    (
        "src/scorecard/events.py",
        "_now_tpe",
        "datetime.now(_TZ_TPE)",
    ): {"reason": "scheduling now: scorecard events Taipei clock helper"},
    (
        "src/scorecard/generate.py",
        "_tpe",
        "datetime.now(TZ_TPE)",
    ): {"reason": "scheduling now: scorecard generate Taipei clock helper"},
}

_WATCH_METHODS = {
    "datetime": frozenset({"now", "today", "utcnow"}),
    "date": frozenset({"today"}),
    "time": frozenset({"time"}),
}


def _norm_call(text: str) -> str:
    return " ".join(text.split())


def _booking_files() -> list[Path]:
    files = [ROOT / "src" / "live" / "live_runner.py"]
    for folder in (ROOT / "src" / "portfolio", ROOT / "src" / "scorecard"):
        files.extend(sorted(folder.rglob("*.py")))
    return files


class _AliasMap:
    """Local name -> ('mod', 'datetime'|'time') or ('cls', 'datetime'|'date')."""

    def __init__(self) -> None:
        self.names: dict[str, tuple[str, str]] = {}

    def add_import(self, node: ast.Import) -> None:
        for alias in node.names:
            local = alias.asname or alias.name
            if alias.name == "datetime":
                self.names[local] = ("mod", "datetime")
            elif alias.name == "time":
                self.names[local] = ("mod", "time")

    def add_import_from(self, node: ast.ImportFrom) -> None:
        mod = node.module or ""
        for alias in node.names:
            local = alias.asname or alias.name
            if mod == "datetime" and alias.name in ("datetime", "date"):
                self.names[local] = ("cls", alias.name)
            elif mod == "time" and alias.name == "time":
                self.names[local] = ("func", "time")


def _attr_chain(node: ast.AST) -> list[str] | None:
    parts: list[str] = []
    cur = node
    while isinstance(cur, ast.Attribute):
        parts.append(cur.attr)
        cur = cur.value
    if isinstance(cur, ast.Name):
        parts.append(cur.id)
        parts.reverse()
        return parts
    return None


def _classify_call(node: ast.Call, aliases: _AliasMap) -> str | None:
    """Return the watched method family if this call is a wall-clock read."""
    func = node.func
    if isinstance(func, ast.Name):
        kind = aliases.names.get(func.id)
        if kind == ("func", "time"):
            return "time.time"
        return None
    if not isinstance(func, ast.Attribute):
        return None
    chain = _attr_chain(func)
    if not chain or len(chain) < 2:
        return None
    method = chain[-1]
    owner = chain[-2]
    root = chain[0]
    binding = aliases.names.get(root)

    # datetime.now / date.today after "from datetime import datetime [as clock]"
    if len(chain) == 2 and binding is not None and binding[0] == "cls":
        cls_name = binding[1]
        if method in _WATCH_METHODS.get(cls_name, ()):
            return f"{cls_name}.{method}"
    if len(chain) == 2 and binding == ("mod", "time") and owner == root and method == "time":
        return "time.time"
    # import datetime; datetime.datetime.now / datetime.date.today
    if (
        len(chain) == 3
        and binding == ("mod", "datetime")
        and owner in ("datetime", "date")
        and method in _WATCH_METHODS.get(owner, ())
    ):
        return f"{owner}.{method}"
    return None


def _qualname(stack: list[ast.AST]) -> str:
    parts: list[str] = []
    for node in stack:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            parts.append(node.name)
    return ".".join(parts) if parts else "<module>"


def _scan_file(path: Path) -> list[tuple[str, str, str, int, str]]:
    """Return (relpath, qualname, call_text, lineno, family) for each hit."""
    src = path.read_text(encoding="utf-8")
    tree = ast.parse(src, filename=str(path))
    aliases = _AliasMap()
    hits: list[tuple[str, str, str, int, str]] = []
    try:
        rel = path.relative_to(ROOT).as_posix()
    except ValueError:
        rel = path.name

    def walk(node: ast.AST, stack: list[ast.AST]) -> None:
        if isinstance(node, ast.Import):
            aliases.add_import(node)
        elif isinstance(node, ast.ImportFrom):
            aliases.add_import_from(node)
        elif isinstance(node, ast.Call):
            family = _classify_call(node, aliases)
            if family is not None:
                raw = ast.get_source_segment(src, node) or ast.unparse(node)
                hits.append((rel, _qualname(stack), _norm_call(raw), node.lineno, family))
        stack.append(node)
        for child in ast.iter_child_nodes(node):
            walk(child, stack)
        stack.pop()

    walk(tree, [])
    return hits


def _scan_all() -> list[tuple[str, str, str, int, str]]:
    hits: list[tuple[str, str, str, int, str]] = []
    for path in _booking_files():
        hits.extend(_scan_file(path))
    return hits


def test_no_new_wallclock_calls_on_booking_paths():
    hits = _scan_all()
    unknown: list[str] = []
    pending: list[str] = []
    for rel, qual, call, lineno, _family in hits:
        key = (rel, qual, call)
        entry = ALLOWLIST.get(key)
        if entry is None:
            unknown.append(
                f"{rel}:{lineno}: unallowlisted wall-clock call {call} in {qual}. "
                f"Add ({rel!r}, {qual!r}, {call!r}) to ALLOWLIST in "
                f"tests/test_no_wallclock_in_booking.py with a one-line reason "
                f"(heartbeat, saved_at, scheduling now, logging)."
            )
            continue
        status = entry.get("status") or ""
        if status.startswith("pending-fix"):
            pending.append(
                f"{status}: {rel}:{lineno} {qual} {call} — {entry['reason']}"
            )
    for line in pending:
        print(line)
    assert not unknown, "new wall-clock calls on booking paths:\n" + "\n".join(unknown)


def test_allowlist_has_no_stale_entries():
    hits = _scan_all()
    live = {(rel, qual, call) for rel, qual, call, _lineno, _family in hits}
    stale = [key for key in ALLOWLIST if key not in live]
    assert not stale, (
        "allowlist entries that no longer match a real call "
        "(remove or update them):\n"
        + "\n".join(f"  {key}" for key in stale)
    )


def test_scanner_resolves_import_aliases(tmp_path):
    """from-import, module alias, and datetime.datetime.now all count."""
    sample = tmp_path / "clocks.py"
    sample.write_text(
        "import datetime as dt\n"
        "import time as t\n"
        "from datetime import datetime as clock, date as d\n"
        "from time import time as unix\n"
        "def f():\n"
        "    dt.datetime.now()\n"
        "    dt.datetime.today()\n"
        "    dt.datetime.utcnow()\n"
        "    clock.now()\n"
        "    d.today()\n"
        "    t.time()\n"
        "    unix()\n",
        encoding="utf-8",
    )
    # Point the scanner at this file by scanning it directly.
    hits = _scan_file(sample)
    families = sorted(family for _rel, _q, _c, _n, family in hits)
    assert families == [
        "date.today",
        "datetime.now",
        "datetime.now",
        "datetime.today",
        "datetime.utcnow",
        "time.time",
        "time.time",
    ]
