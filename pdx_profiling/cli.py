"""
pdx-profiling: Paradox (EU5) script profiler analyzer.

Reads the CSV the game writes when you dump profiling data from the console
and turns 60k rows into a short report you can actually act on.

Commands:
    pdx-profiling                  analyze the newest profiling CSV in the log dir
    pdx-profiling <file> [...]     analyze a specific CSV
    pdx-profiling compare A B      diff two dumps (before/after an optimization)
    pdx-profiling list             show available profiling CSVs

Filters:
    -k, --kind SUBSTR              only entries whose kind contains SUBSTR
                                   (effect, event, trigger, script_value, mtth)
    -n, --top, --first N           rows per section (default 20)

Exit codes: 0 = report produced, 2 = tool failure.
"""

import argparse
import csv
import json
import os
import re
import sys
import time
from collections import defaultdict
from datetime import datetime
from pathlib import Path

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

DEFAULT_LOGS_DIR = Path(
    "/mnt/c/Users/Mjaklitsch/Documents/Paradox Interactive/Europa Universalis V/logs")
DEFAULT_MOD_DIR = Path(
    "/mnt/c/Users/Mjaklitsch/Documents/Paradox Interactive/Europa Universalis V/mod")
LOGS_CONFIG_PATH = Path.home() / ".config" / "pdx-logs.json"
CONFIG_PATH = Path.home() / ".config" / "pdx-profiling.json"
CACHE_PATH = Path.home() / ".cache" / "pdx-profiling" / "mod-index.json"
CACHE_TTL_SECONDS = 3600

DOMAINS = ("in_game", "main_menu", "loading_screen")
VANILLA = "<vanilla>"

# Columns the game writes. Average Time (Inclusive/Exclusive) are rounded to
# three decimals in the dump, so they read as 0 for nearly every row; we
# recompute per-call cost from Self Time / Call Count instead.
COL_LOCATION = "File Location"
COL_BOTTLENECK = "Bottleneck Time"
COL_CALLS = "Call Count"
COL_MAX = "Max Time"
COL_SELF = "Self Time"
COL_TOTAL = "Total Time"


def load_config():
    cfg = {"logs_dir": None, "mod_dir": None}
    for path in (LOGS_CONFIG_PATH, CONFIG_PATH):
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            continue
        if data.get("logs_dir"):
            cfg["logs_dir"] = str(data["logs_dir"])
        if data.get("mod_dir"):
            cfg["mod_dir"] = str(data["mod_dir"])
    return cfg


def resolve_logs_dir(cfg):
    env = os.environ.get("PDX_LOG_DIR")
    if env:
        return Path(env)
    if cfg.get("logs_dir"):
        return Path(cfg["logs_dir"])
    return DEFAULT_LOGS_DIR


def resolve_mod_dir(cfg):
    env = os.environ.get("PDX_MOD_DIR")
    if env:
        return Path(env)
    if cfg.get("mod_dir"):
        return Path(cfg["mod_dir"])
    return DEFAULT_MOD_DIR


# ---------------------------------------------------------------------------
# Mod ownership index
# ---------------------------------------------------------------------------

def build_mod_index(mod_dir):
    """Map a domain-relative script path to the deployed mods that ship it.

    The profiler writes paths with the domain stripped, so
    'common/scripted_effects/x.txt' is really '<root>/in_game/common/...'.
    Only deployed mod roots are indexed: dot-directories (.dev-mods and the
    worktrees under them) are what you edit, not what the game loaded.
    """
    index = defaultdict(set)
    if not mod_dir.is_dir():
        return index
    for mod in sorted(mod_dir.iterdir()):
        if not mod.is_dir() or mod.name.startswith("."):
            continue
        for domain in DOMAINS:
            base = mod / domain
            if not base.is_dir():
                continue
            base_str = str(base)
            for dirpath, _dirnames, filenames in os.walk(base):
                rel_dir = os.path.relpath(dirpath, base_str)
                for name in filenames:
                    rel = name if rel_dir == "." else os.path.join(rel_dir, name)
                    index[rel.replace("\\", "/")].add(mod.name)
    return index


def load_mod_index(mod_dir, refresh=False):
    """Return the ownership index, cached because the walk costs a few seconds."""
    try:
        mods = sorted(d.name for d in mod_dir.iterdir()
                      if d.is_dir() and not d.name.startswith("."))
    except OSError:
        return {}
    signature = {"mod_dir": str(mod_dir), "mods": mods}

    if not refresh:
        try:
            with open(CACHE_PATH, encoding="utf-8") as f:
                cached = json.load(f)
            fresh = time.time() - cached.get("built_at", 0) < CACHE_TTL_SECONDS
            if fresh and cached.get("signature") == signature:
                return {k: set(v) for k, v in cached["index"].items()}
        except (OSError, ValueError, KeyError):
            pass

    index = build_mod_index(mod_dir)
    try:
        CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
        with open(CACHE_PATH, "w", encoding="utf-8") as f:
            json.dump({
                "built_at": time.time(),
                "signature": signature,
                "index": {k: sorted(v) for k, v in index.items()},
            }, f)
    except OSError:
        pass
    return index


def owners_of(path, index):
    """List the mods that ship a script path, or [VANILLA] if none do.

    A path present in more than one mod is a load-order collision: only the
    last mod in order actually ran, and the profiler cannot tell us which.
    Every claimant is kept so the ambiguity stays visible.
    """
    owners = index.get(path)
    if not owners:
        return [VANILLA]
    return sorted(owners)


# ---------------------------------------------------------------------------
# Source classification
#
# The dump says where time was spent but not what was being done there. We
# read the mod's own script back off disk and label each profiled line by the
# kind of work it performs, so the report can answer "how much of the budget
# goes on writing variables" rather than only "which line is hot".
#
# Vanilla is not classified: the game ships its script inside archives, so
# there is nothing on disk to read.
# ---------------------------------------------------------------------------

# Ordered most specific first. The first rule that matches a line wins, so
# arithmetic must come after the named operations that also open a block.
WORK_RULES = [
    ("applying modifiers",
     r'^(add|remove|change)_(location_|country_|province_)?modifier(_size)?\b'),
    ("reading modifiers", r'(^|[\s=.])(\w+\.)*modifier:'),
    ("variable map writes",
     r'^(add_to|remove_from|clear)_(global_)?variable_map\b'),
    ("variable map reads", r'variable_map\('),
    ("economy lookups",
     r'\b(estate_power|local_relative_estate_power|estate_taxable_income'
     r'|estate_gold|goods_output|price_in_market|country_economical_base'
     r'|market_access|employment_percentage|peasant_enfranchisment)\b'),
    ("stored variable writes", r'^(set|change|remove)_(global_)?variable\b'),
    ("scratch local writes", r'^(set|change|remove)_local_variable\b'),
    ("saving scopes", r'^save_(temporary_)?scope(_value)?_as\b'),
    ("looping", r'^(every|ordered|random|any)_\w+\s*=\s*\{'),
    ("conditionals",
     r'^(if|else_if|else|limit|NOT|OR|AND|NAND|NOR|trigger_if|trigger_else'
     r'|is_key_in_variable_map|has_variable|has_global_variable|exists)\b'),
    ("arithmetic",
     r'^(value|add|subtract|multiply|divide|modulo|min|max|round|ceiling'
     r'|floor|pow|fixed_range|integer_range)\b'),
    ("calling other effects", r'^[a-z_]\w*\s*=\s*yes\s*$'),
    ("scope switches",
     r'^((scope:[\w$]+|owner|controller|capital|capital_location|market'
     r'|location|province|area|region|country|culture|religion|ruler|heir'
     r'|prev|prevprev|root|this|from|liege|overlord)(\.[\w:$]+)*)'
     r'\s*=\s*\{\s*$'),
]
WORK_RULES = [(name, re.compile(rx)) for name, rx in WORK_RULES]

# When a line carries no construct of its own (a blank line, a lone brace, a
# 'name = x' argument), the work belongs to the block it sits inside.
KIND_FALLBACK = {
    "trigger": "conditionals",
    "script_value": "arithmetic",
    "script_math": "arithmetic",
    "named_script_value": "arithmetic",
}


class SourceIndex:
    """Reads deployed mod script off disk and labels lines by what they do.

    Per file we keep three things: the text of each line, the line that opened
    the block each line sits in, and the top-level definition each line falls
    under. The second is what makes closing braces and blank lines land on the
    construct they belong to instead of in an 'other' bucket.
    """

    def __init__(self, mod_dir):
        self.mod_dir = mod_dir
        self._files = {}

    def _load(self, path, owners):
        key = (path, tuple(owners))
        if key in self._files:
            return self._files[key]
        parsed = None
        for owner in owners:
            if owner == VANILLA:
                continue
            for domain in DOMAINS:
                candidate = self.mod_dir / owner / domain / path
                if candidate.is_file():
                    try:
                        text = candidate.read_text(encoding="utf-8-sig")
                    except OSError:
                        continue
                    parsed = self._parse(text.split("\n"))
                    break
            if parsed:
                break
        self._files[key] = parsed
        return parsed

    @staticmethod
    def _parse(lines):
        opened_by = {}
        defined_in = {}
        defined_at = {}
        stack = []
        depth = 0
        current = None
        current_at = None
        for i, raw in enumerate(lines, 1):
            code = raw.split("#")[0]
            match = re.match(r'^([A-Za-z_$][\w$]*)\s*=\s*\{', code)
            if depth == 0 and match:
                current = match.group(1)
                current_at = i
            opened_by[i] = stack[-1] if stack else i
            defined_in[i] = current
            defined_at[i] = current_at
            opens = code.count("{")
            closes = code.count("}")
            for _ in range(opens):
                stack.append(i)
            for _ in range(closes):
                if stack:
                    stack.pop()
            depth += opens - closes
            if current and depth <= 0:
                current = None
                current_at = None
        return {"lines": lines, "opened_by": opened_by,
                "defined_in": defined_in, "defined_at": defined_at}

    @staticmethod
    def _label(text):
        stripped = text.split("#")[0].strip()
        if not stripped:
            return None
        for name, rx in WORK_RULES:
            if rx.search(stripped):
                return name
        return None

    def classify(self, entry):
        """Return (work, system) for an entry, or (None, None) if unreadable."""
        parsed = self._load(entry.path, entry.owners)
        if not parsed:
            return None, None
        try:
            n = int(entry.line)
        except (TypeError, ValueError):
            return None, None
        lines = parsed["lines"]
        if not 1 <= n <= len(lines):
            return None, None
        system = parsed["defined_in"].get(n) or "(file top level)"
        # The line itself, then the block it sits in, then what the engine
        # says it was doing.
        work = self._label(lines[n - 1])
        if work is None:
            opener = parsed["opened_by"].get(n, n)
            if opener != n:
                work = self._label(lines[opener - 1])
        # What is left is the definition's own opening line, or a blank or
        # comment line sitting straight in its body. Both are the engine
        # entering the effect and stepping through it rather than any one
        # statement, so they are counted together as dispatch.
        if work is None:
            opener = parsed["opened_by"].get(n, n)
            at = parsed["defined_at"].get(n)
            if at == n or (at is not None and opener == at):
                work = "effect dispatch"
        if work is None:
            work = KIND_FALLBACK.get(entry.kind, "other")
        return work, system


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------

def to_float(text):
    if not text:
        return 0.0
    try:
        return float(text.strip().replace(",", "."))
    except ValueError:
        return 0.0


def to_int(text):
    if not text:
        return 0
    try:
        return int(float(text.strip().replace(",", ".")))
    except ValueError:
        return 0


class Entry:
    """One script location, with every call-tree root for it folded together.

    The dump lists a location once per root it was reached from, so the same
    line can appear twenty times. Counts and times add up across those rows;
    the worst single call is the largest of them.
    """

    __slots__ = ("kind", "path", "line", "calls", "self_time", "total_time",
                 "bottleneck", "max_time", "roots", "owners")

    def __init__(self, kind, path, line):
        self.kind = kind
        self.path = path
        self.line = line
        self.calls = 0
        self.self_time = 0.0
        self.total_time = 0.0
        self.bottleneck = 0.0
        self.max_time = 0.0
        self.roots = 0
        self.owners = [VANILLA]

    @property
    def location(self):
        return "%s:%s" % (self.path, self.line)

    @property
    def owner_label(self):
        """One mod name, or 'name +N' when several mods ship the same path."""
        if len(self.owners) == 1:
            return self.owners[0]
        return "%s +%d" % (self.owners[0], len(self.owners) - 1)

    @property
    def us_per_call(self):
        return (self.self_time / self.calls) * 1e6 if self.calls else 0.0


def parse_csv(path):
    """Read the dump into per-location entries. Returns (entries, row_count)."""
    entries = {}
    rows = 0
    unparsed = 0
    with open(path, encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f, delimiter=";")
        if not reader.fieldnames or COL_LOCATION not in reader.fieldnames:
            raise ValueError(
                "not a profiling dump: expected a ';'-delimited header with a "
                "'%s' column" % COL_LOCATION)
        for row in reader:
            location = (row.get(COL_LOCATION) or "").strip()
            if not location:
                continue
            rows += 1
            if " @ " not in location:
                unparsed += 1
                continue
            kind, rest = location.split(" @ ", 1)
            path_part, _, line = rest.rpartition(":")
            if not path_part:
                path_part, line = rest, "?"
            key = (kind, path_part, line)
            entry = entries.get(key)
            if entry is None:
                entry = entries[key] = Entry(kind, path_part, line)
            entry.roots += 1
            entry.calls += to_int(row.get(COL_CALLS))
            entry.self_time += to_float(row.get(COL_SELF))
            entry.total_time += to_float(row.get(COL_TOTAL))
            entry.bottleneck += to_float(row.get(COL_BOTTLENECK))
            entry.max_time = max(entry.max_time, to_float(row.get(COL_MAX)))
    return list(entries.values()), rows, unparsed


def attribute(entries, index):
    cache = {}
    for entry in entries:
        owners = cache.get(entry.path)
        if owners is None:
            owners = cache[entry.path] = owners_of(entry.path, index)
        entry.owners = owners


# ---------------------------------------------------------------------------
# Formatting
# ---------------------------------------------------------------------------

def fmt_time(seconds):
    if seconds >= 1:
        return "%.3fs" % seconds
    if seconds >= 0.001:
        return "%.0fms" % (seconds * 1000)
    if seconds > 0:
        return "%.2fms" % (seconds * 1000)
    return "0"


def fmt_signed_time(seconds):
    sign = "+" if seconds >= 0 else "-"
    return sign + fmt_time(abs(seconds))


def fmt_int(value):
    return "{:,}".format(value)


def fmt_pct(part, whole):
    return "%.1f%%" % (100.0 * part / whole) if whole else "0.0%"


def short_owner(owner, width=30):
    if len(owner) <= width:
        return owner
    return owner[:width - 1] + "…"


def print_table(rows, headers, aligns, out):
    if not rows:
        out.append("  (none)")
        return
    widths = [len(h) for h in headers]
    for row in rows:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], len(cell))
    def render(cells):
        parts = []
        for i, cell in enumerate(cells):
            parts.append(cell.rjust(widths[i]) if aligns[i] == ">"
                         else cell.ljust(widths[i]))
        return "  " + "  ".join(parts).rstrip()
    out.append(render(headers))
    for row in rows:
        out.append(render(row))


# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------

def build_report(path, entries, rows, unparsed, args):
    total_self = sum(e.self_time for e in entries)
    total_inclusive = sum(e.total_time for e in entries)
    total_calls = sum(e.calls for e in entries)
    files = {e.path for e in entries}
    out = []

    stamp = datetime.fromtimestamp(path.stat().st_mtime).strftime("%Y-%m-%d %H:%M")
    out.append("PDX PROFILING: %s" % path.name)
    out.append("Dumped: %s" % stamp)
    out.append("%s rows -> %s locations in %s files"
               % (fmt_int(rows), fmt_int(len(entries)), fmt_int(len(files))))
    out.append("Script self time: %s across %s calls"
               % (fmt_time(total_self), fmt_int(total_calls)))
    if unparsed:
        out.append("Unparsed rows: %s" % fmt_int(unparsed))

    by_kind_self = defaultdict(float)
    for e in entries:
        by_kind_self[e.kind] += e.self_time
    kind_parts = sorted(by_kind_self.items(), key=lambda kv: -kv[1])
    top_kinds = [(k, v) for k, v in kind_parts if v / total_self >= 0.005]
    rest = sum(v for k, v in kind_parts if v / total_self < 0.005)
    kind_summary = ", ".join("%s %s" % (fmt_pct(v, total_self), k)
                             for k, v in top_kinds)
    if rest > 0:
        kind_summary += ", %s other" % fmt_pct(rest, total_self)
    if kind_summary:
        out.append("By kind: %s" % kind_summary)

    if total_self <= 0:
        out.append("")
        out.append("Every row reports zero self time. The dump captured no "
                   "measurable script work.")
        return "\n".join(out)

    # --- ownership ---------------------------------------------------------
    by_owner_self = defaultdict(float)
    by_owner_calls = defaultdict(int)
    by_owner_files = defaultdict(set)
    shared_self = defaultdict(float)
    shared_owners = {}
    for e in entries:
        for owner in e.owners:
            by_owner_self[owner] += e.self_time
            by_owner_calls[owner] += e.calls
            by_owner_files[owner].add(e.path)
        if len(e.owners) > 1:
            shared_self[e.path] += e.self_time
            shared_owners[e.path] = e.owners

    out.append("")
    out.append("SELF TIME BY OWNER")
    table = []
    for owner in sorted(by_owner_self, key=lambda o: -by_owner_self[o]):
        if by_owner_self[owner] <= 0 and owner != VANILLA:
            continue
        table.append([
            short_owner(owner, 44),
            fmt_time(by_owner_self[owner]),
            fmt_pct(by_owner_self[owner], total_self),
            fmt_int(by_owner_calls[owner]),
            str(len(by_owner_files[owner])),
        ])
    print_table(table, ["owner", "self", "%", "calls", "files"],
                ["<", ">", ">", ">", ">"], out)
    if shared_self:
        out.append("  Percentages can pass 100: a file shipped by several mods")
        out.append("  is counted for each of them. See the next section.")

    # --- collisions --------------------------------------------------------
    if shared_self:
        out.append("")
        out.append("PATHS SHIPPED BY MORE THAN ONE MOD  (%d files)" % len(shared_self))
        out.append("  Only the last mod in load order actually ran. The dump does")
        out.append("  not record which, so this cost belongs to exactly one of the")
        out.append("  mods listed and is guesswork for the rest.")
        table = []
        for path_name in sorted(shared_self, key=lambda p: -shared_self[p])[:args.top]:
            table.append([
                fmt_time(shared_self[path_name]),
                path_name,
                ", ".join(shared_owners[path_name]),
            ])
        print_table(table, ["self", "file", "claimed by"], [">", "<", "<"], out)

    scope = entries
    if args.mod:
        needle = args.mod.lower()
        scope = [e for e in entries
                 if any(needle in owner.lower() for owner in e.owners)]
        out.append("")
        out.append("Filtered to owner matching %r: %s locations"
                   % (args.mod, fmt_int(len(scope))))
    elif args.mods_only:
        scope = [e for e in entries if e.owners != [VANILLA]]
        out.append("")
        out.append("Filtered to mod-owned locations: %s" % fmt_int(len(scope)))
    elif args.vanilla_only:
        scope = [e for e in entries if e.owners == [VANILLA]]
        out.append("")
        out.append("Filtered to vanilla locations: %s" % fmt_int(len(scope)))
    if args.path_filter:
        needle = args.path_filter.lower()
        scope = [e for e in scope if needle in e.path.lower()]
        out.append("")
        out.append("Filtered to paths matching %r: %s locations"
                   % (args.path_filter, fmt_int(len(scope))))
    if args.kind:
        needle = args.kind.lower()
        scope = [e for e in scope if needle in e.kind.lower()]
        out.append("")
        out.append("Filtered to kind matching %r: %s locations"
                   % (args.kind, fmt_int(len(scope))))
    if not scope:
        out.append("")
        out.append("No locations matched the filters.")
        return "\n".join(out)

    top = args.top

    # --- hotspots ----------------------------------------------------------
    out.append("")
    out.append("TOP %d BY SELF TIME  (time spent on this line itself)" % top)
    table = []
    for e in sorted(scope, key=lambda e: -e.self_time)[:top]:
        table.append([
            fmt_time(e.self_time),
            fmt_pct(e.self_time, total_self),
            fmt_int(e.calls),
            "%.2f" % e.us_per_call,
            e.kind,
            e.location,
            short_owner(e.owner_label),
        ])
    print_table(table, ["self", "%", "calls", "us/call", "kind", "location", "owner"],
                [">", ">", ">", ">", "<", "<", "<"], out)

    # --- files -------------------------------------------------------------
    by_file_self = defaultdict(float)
    by_file_calls = defaultdict(int)
    by_file_owner = {}
    for e in scope:
        by_file_self[e.path] += e.self_time
        by_file_calls[e.path] += e.calls
        by_file_owner[e.path] = e.owner_label
    out.append("")
    out.append("TOP %d FILES BY SELF TIME" % top)
    table = []
    for path_name in sorted(by_file_self, key=lambda p: -by_file_self[p])[:top]:
        table.append([
            fmt_time(by_file_self[path_name]),
            fmt_pct(by_file_self[path_name], total_self),
            fmt_int(by_file_calls[path_name]),
            path_name,
            short_owner(by_file_owner[path_name]),
        ])
    print_table(table, ["self", "%", "calls", "file", "owner"],
                [">", ">", ">", "<", "<"], out)

    # --- what the work actually is -----------------------------------------
    if not args.no_source:
        sources = SourceIndex(resolve_mod_dir(load_config()))
        work_self = defaultdict(float)
        work_calls = defaultdict(int)
        system_self = defaultdict(float)
        system_calls = defaultdict(int)
        system_work = defaultdict(lambda: defaultdict(float))
        classified = 0.0
        for e in scope:
            if e.owners == [VANILLA]:
                continue
            work, system = sources.classify(e)
            if work is None:
                continue
            classified += e.self_time
            work_self[work] += e.self_time
            work_calls[work] += e.calls
            system_self[system] += e.self_time
            system_calls[system] += e.calls
            system_work[system][work] += e.self_time

        if work_self:
            out.append("")
            out.append("WHAT THE TIME GOES INTO  (mod script only, %s of it read back"
                       " off disk)" % fmt_time(classified))
            table = []
            for work in sorted(work_self, key=lambda w: -work_self[w]):
                calls = work_calls[work]
                table.append([
                    fmt_time(work_self[work]),
                    fmt_pct(work_self[work], classified),
                    fmt_int(calls),
                    "%.4f" % ((work_self[work] / calls) * 1e6 if calls else 0),
                    work,
                ])
            print_table(table, ["self", "%", "calls", "us/call", "work"],
                        [">", ">", ">", ">", "<"], out)
            out.append("  Vanilla is absent: its script lives in archives, so")
            out.append("  there is nothing on disk to read a line back from.")

            out.append("")
            out.append("TIME BY SYSTEM  (the definition the time sits inside)")
            table = []
            for system in sorted(system_self, key=lambda s: -system_self[s])[:top]:
                parts = sorted(system_work[system].items(), key=lambda kv: -kv[1])
                mix = ", ".join("%s %s" % (fmt_pct(v, system_self[system]), k)
                                for k, v in parts[:3])
                table.append([
                    fmt_time(system_self[system]),
                    fmt_pct(system_self[system], classified),
                    fmt_int(system_calls[system]),
                    system,
                    mix,
                ])
            print_table(table, ["self", "%", "calls", "system", "mostly"],
                        [">", ">", ">", "<", "<"], out)

    # --- entry points ------------------------------------------------------
    out.append("")
    out.append("TOP %d BY TOTAL TIME  (this line plus everything it calls)" % top)
    table = []
    for e in sorted(scope, key=lambda e: -e.total_time)[:top]:
        table.append([
            fmt_time(e.total_time),
            fmt_time(e.self_time),
            fmt_int(e.calls),
            e.kind,
            e.location,
            short_owner(e.owner_label),
        ])
    print_table(table, ["total", "self", "calls", "kind", "location", "owner"],
                [">", ">", ">", "<", "<", "<"], out)
    out.append("  Total time counts a caller and its callees both, so these")
    out.append("  figures overlap and sum to %s against %s of real work."
               % (fmt_time(total_inclusive), fmt_time(total_self)))
    out.append("  Read this list as \"which system to attack\", then use self")
    out.append("  time to find the line inside it that costs the money.")

    # --- call counts -------------------------------------------------------
    out.append("")
    out.append("TOP %d BY CALL COUNT  (cheap now, but these scale with the game)" % top)
    table = []
    for e in sorted(scope, key=lambda e: -e.calls)[:top]:
        table.append([
            fmt_int(e.calls),
            fmt_time(e.self_time),
            "%.2f" % e.us_per_call,
            e.kind,
            e.location,
            short_owner(e.owner_label),
        ])
    print_table(table, ["calls", "self", "us/call", "kind", "location", "owner"],
                [">", ">", ">", "<", "<", "<"], out)

    # --- spikes ------------------------------------------------------------
    spikes = [e for e in scope if e.max_time >= args.spike]
    if spikes:
        out.append("")
        out.append("SLOWEST SINGLE CALLS  (>= %s in one call: stutter suspects)"
                   % fmt_time(args.spike))
        table = []
        for e in sorted(spikes, key=lambda e: -e.max_time)[:top]:
            table.append([
                fmt_time(e.max_time),
                fmt_int(e.calls),
                e.kind,
                e.location,
                short_owner(e.owner_label),
            ])
        print_table(table, ["worst", "calls", "kind", "location", "owner"],
                    [">", ">", "<", "<", "<"], out)

    # --- per-month estimate --------------------------------------------------
    on_action_events = [e for e in scope if e.kind == "on_actions (events)"]
    if on_action_events:
        pulse = max(on_action_events, key=lambda e: e.calls)
        country_months = pulse.calls

        yearly_on = [e for e in on_action_events
                     if e is not pulse and e.calls > 0
                     and e.calls < country_months * 0.15]
        yearly_calls = max((e.calls for e in yearly_on), default=0)

        if country_months > 0:
            scope_self = sum(e.self_time for e in scope)
            yearly_paths = set()
            for e in yearly_on:
                yearly_paths.add(e.path)
            yearly_total = sum(e.self_time for e in scope if e.path in yearly_paths)

            avg = scope_self / country_months
            monthly_only = scope_self - yearly_total
            light = monthly_only / country_months
            heavy = light
            if yearly_calls > 0:
                heavy = light + (yearly_total / yearly_calls)

            out.append("")
            out.append("PER COUNTRY-MONTH COST  (%s ticks from %s)"
                       % (fmt_int(country_months), pulse.location))
            out.append("  Average:      %s" % fmt_time(avg))
            out.append("  Light month:  %s  (monthly tick only)" % fmt_time(light))
            out.append("  Heavy month:  %s  (monthly + yearly)" % fmt_time(heavy))
            if yearly_calls > 0:
                out.append("  Yearly adds:  %s per country (%s ticks)"
                           % (fmt_time(yearly_total / yearly_calls),
                              fmt_int(yearly_calls)))
            out.append("  Events run in parallel; wall-clock cost is lower")
            out.append("  than the self-time sum.")

    return "\n".join(out)


def build_json(path, entries, rows, args):
    total_self = sum(e.self_time for e in entries)
    by_owner = defaultdict(float)
    for e in entries:
        for owner in e.owners:
            by_owner[owner] += e.self_time
    ranked = sorted(entries, key=lambda e: -e.self_time)[:args.top]
    return json.dumps({
        "file": str(path),
        "rows": rows,
        "locations": len(entries),
        "total_self_time": round(total_self, 6),
        "total_calls": sum(e.calls for e in entries),
        "self_time_by_owner": {k: round(v, 6) for k, v in
                               sorted(by_owner.items(), key=lambda kv: -kv[1])},
        "hotspots": [{
            "kind": e.kind,
            "location": e.location,
            "owners": e.owners,
            "self_time": round(e.self_time, 6),
            "total_time": round(e.total_time, 6),
            "calls": e.calls,
            "us_per_call": round(e.us_per_call, 3),
            "max_time": round(e.max_time, 6),
        } for e in ranked],
    }, indent=2)


# ---------------------------------------------------------------------------
# Compare
# ---------------------------------------------------------------------------

def build_compare(path_a, entries_a, path_b, entries_b, args):
    """Diff two dumps so an optimization can be scored instead of guessed at."""
    if args.kind:
        needle = args.kind.lower()
        entries_a = [e for e in entries_a if needle in e.kind.lower()]
        entries_b = [e for e in entries_b if needle in e.kind.lower()]
    a = {(e.kind, e.location): e for e in entries_a}
    b = {(e.kind, e.location): e for e in entries_b}
    self_a = sum(e.self_time for e in entries_a)
    self_b = sum(e.self_time for e in entries_b)
    calls_a = sum(e.calls for e in entries_a)
    calls_b = sum(e.calls for e in entries_b)

    out = []
    out.append("PDX PROFILING COMPARE")
    out.append("  before: %s" % path_a.name)
    out.append("  after:  %s" % path_b.name)
    out.append("")
    out.append("Self time: %s -> %s  (%+.1f%%)"
               % (fmt_time(self_a), fmt_time(self_b),
                  100.0 * (self_b - self_a) / self_a if self_a else 0.0))
    out.append("Calls:     %s -> %s  (%+.1f%%)"
               % (fmt_int(calls_a), fmt_int(calls_b),
                  100.0 * (calls_b - calls_a) / calls_a if calls_a else 0.0))
    out.append("")
    out.append("Per-call costs are session-length independent; total time is not.")

    min_us = args.min_delta

    deltas = []
    for key in set(a) | set(b):
        ea = a.get(key)
        eb = b.get(key)
        us_before = ea.us_per_call if ea else 0.0
        us_after = eb.us_per_call if eb else 0.0
        if abs(us_after - us_before) < min_us:
            continue
        calls_before = ea.calls if ea else 0
        calls_after = eb.calls if eb else 0
        owner = (eb.owner_label if eb else ea.owner_label)
        deltas.append((us_after - us_before, us_before, us_after,
                        calls_before, calls_after, key, owner))

    worse = sorted((d for d in deltas if d[0] > 0), key=lambda d: -d[0])[:args.top]
    better = sorted((d for d in deltas if d[0] < 0), key=lambda d: d[0])[:args.top]

    def fmt_us(us):
        return "%.2f" % us

    def fmt_us_delta(us):
        return "%+.2f" % us

    for title, group in (("REGRESSED  (us/call)", worse),
                         ("IMPROVED  (us/call)", better)):
        out.append("")
        out.append("%s" % title)
        table = []
        for delta, before, after, calls_b, calls_a, key, owner in group:
            table.append([
                fmt_us_delta(delta),
                fmt_us(before),
                fmt_us(after),
                fmt_int(calls_b),
                fmt_int(calls_a),
                key[0],
                key[1],
                short_owner(owner),
            ])
        print_table(table, ["delta", "before", "after", "calls(b)", "calls(a)",
                            "kind", "location", "owner"],
                    [">", ">", ">", ">", ">", "<", "<", "<"], out)

    out.append("")
    out.append("TOTAL SELF TIME  (varies with session length)")
    out.append("  before: %s across %s calls" % (fmt_time(self_a), fmt_int(calls_a)))
    out.append("  after:  %s across %s calls" % (fmt_time(self_b), fmt_int(calls_b)))
    return "\n".join(out)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def fail(message):
    """Abort with the documented tool-failure code."""
    print("pdx-profiling: %s" % message, file=sys.stderr)
    raise SystemExit(2)


def find_dumps(logs_dir):
    if not logs_dir.is_dir():
        return []
    found = [p for p in logs_dir.glob("*.csv") if "profiling" in p.name.lower()]
    return sorted(found, key=lambda p: -p.stat().st_mtime)


def resolve_dump(arg, logs_dir):
    """Accept a path, a bare name, or nothing (newest dump in the log dir)."""
    if arg:
        candidate = Path(arg)
        if candidate.is_file():
            return candidate
        for name in (arg, arg + ".csv"):
            candidate = logs_dir / name
            if candidate.is_file():
                return candidate
        fail("no such profiling dump: %s" % arg)
    dumps = find_dumps(logs_dir)
    if not dumps:
        fail("no profiling CSV in %s\n"
             "Dump one from the in-game console first." % logs_dir)
    return dumps[0]


def load(path, index):
    try:
        entries, rows, unparsed = parse_csv(path)
    except (OSError, ValueError) as exc:
        fail("%s: %s" % (path.name, exc))
    attribute(entries, index)
    return entries, rows, unparsed


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="pdx-profiling",
        description="Analyze an EU5 script profiling CSV dump.")
    parser.add_argument("file", nargs="?",
                        help="Profiling CSV (default: newest in the log dir). "
                             "Also accepts the subcommands 'list' and 'compare'.")
    parser.add_argument("second", nargs="?", help=argparse.SUPPRESS)
    parser.add_argument("third", nargs="?", help=argparse.SUPPRESS)
    parser.add_argument("-n", "--top", "--first", type=int, default=20,
                        help="Rows per section (default 20)")
    parser.add_argument("-k", "--kind", metavar="SUBSTR",
                        help="Only entries whose kind contains SUBSTR "
                             "(e.g. effect, event, trigger, script_value)")
    parser.add_argument("-m", "--mod", metavar="NAME",
                        help="Only locations whose owning mod matches NAME")
    parser.add_argument("--mods-only", action="store_true",
                        help="Only mod-owned locations")
    parser.add_argument("--vanilla-only", action="store_true",
                        help="Only vanilla locations")
    parser.add_argument("-f", "--file-filter", dest="path_filter", metavar="SUBSTR",
                        help="Only locations whose path contains SUBSTR")
    parser.add_argument("--spike", type=float, default=0.01, metavar="SECONDS",
                        help="Slowest-single-call threshold (default 0.01)")
    parser.add_argument("--min-delta", type=float, default=0.01, metavar="US",
                        help="compare: ignore per-call changes below this many "
                             "us/call (default 0.01)")
    parser.add_argument("--refresh", action="store_true",
                        help="Rebuild the mod ownership index instead of using cache")
    parser.add_argument("--no-source", action="store_true",
                        help="skip reading mod script off disk, which drops "
                             "the work and system breakdowns")
    parser.add_argument("--no-owners", action="store_true",
                        help="Skip mod attribution (faster, everything reads vanilla)")
    parser.add_argument("-o", "--output", metavar="PATH",
                        help="Write the report to PATH as well as stdout")
    parser.add_argument("--json", action="store_true",
                        help="Emit JSON instead of the text report")
    args = parser.parse_args(argv)

    cfg = load_config()
    logs_dir = resolve_logs_dir(cfg)
    mod_dir = resolve_mod_dir(cfg)

    if args.file == "list":
        dumps = find_dumps(logs_dir)
        if not dumps:
            print("No profiling CSVs in %s" % logs_dir)
            return 0
        print("Profiling dumps in %s" % logs_dir)
        for p in dumps:
            stamp = datetime.fromtimestamp(p.stat().st_mtime).strftime("%Y-%m-%d %H:%M")
            print("  %-28s %10s KB  %s" % (p.name, fmt_int(p.stat().st_size // 1024), stamp))
        return 0

    index = {} if args.no_owners else load_mod_index(mod_dir, refresh=args.refresh)

    if args.file == "compare":
        if not args.second or not args.third:
            fail("compare needs two files (before, after)")
        path_a = resolve_dump(args.second, logs_dir)
        path_b = resolve_dump(args.third, logs_dir)
        entries_a, _, _ = load(path_a, index)
        entries_b, _, _ = load(path_b, index)
        report = build_compare(path_a, entries_a, path_b, entries_b, args)
    else:
        path = resolve_dump(args.file, logs_dir)
        entries, rows, unparsed = load(path, index)
        report = (build_json(path, entries, rows, args) if args.json
                  else build_report(path, entries, rows, unparsed, args))

    print(report)
    if args.output:
        try:
            Path(args.output).write_text(report + "\n", encoding="utf-8")
        except OSError as exc:
            print("pdx-profiling: could not write %s: %s" % (args.output, exc),
                  file=sys.stderr)
            return 2
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
