"""
pdx-profiling: Paradox (EU5) script profiler analyzer.

Reads the CSV the game writes when you dump profiling data from the console
and turns 60k rows into a short report you can actually act on.

Commands:
    pdx-profiling                  analyze the newest profiling CSV in the log dir
    pdx-profiling <file> [...]     analyze a specific CSV
    pdx-profiling compare A B      diff two dumps (before/after an optimization)
    pdx-profiling list             show available profiling CSVs

Every run archives the live dump as profiling_roots.1.csv, shifting older
copies down to .5 and dropping anything past that, so the previous run is
still there to compare against after the game overwrites the live file.

Ownership:
    -p, --playset NAME             attribute rows to this playset's mods, in its
                                   load order (default: the active playset);
                                   compare takes it twice (before, after)

Filters:
    -k, --kind SUBSTR              only entries whose kind contains SUBSTR
                                   (effect, event, trigger, script_value, mtth)
    -n, --top, --first N           rows per section (default 20)

Exit codes: 0 = report produced, 2 = tool failure.
"""

import argparse
import csv
import hashlib
import json
import os
import re
import shutil
import sys
import time
from bisect import bisect_left, bisect_right
from collections import defaultdict
from datetime import datetime
from pathlib import Path

from pdx_utilities.scanner import split_line
from pdx_utilities.script_parser import parse, tokenize

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

DEFAULT_LOGS_DIR = Path(
    "/mnt/c/Users/Mjaklitsch/Documents/Paradox Interactive/Europa Universalis V/logs")
DEFAULT_MOD_DIR = Path(
    "/mnt/c/Users/Mjaklitsch/Documents/Paradox Interactive/Europa Universalis V/mod")
LOGS_CONFIG_PATH = Path.home() / ".config" / "pdx-logs.json"
CONFIG_PATH = Path.home() / ".config" / "pdx-profiling.json"
CACHE_DIR = Path.home() / ".cache" / "pdx-profiling"
CACHE_TTL_SECONDS = 3600

DOMAINS = ("in_game", "main_menu", "loading_screen")
VANILLA = "<vanilla>"
DEFAULT_GAME_ROOT = Path(
    "/mnt/d/Program Files (x86)/Steam/steamapps/common/Europa Universalis V/game")

# A vanilla on_action that the engine fires once per game month, for one
# random location. Its Call Count is the number of months in the run. The
# line comes from the file on disk (a mod may ship its own copy), and the
# fallback line is where 1.x vanilla puts it.
MONTH_PULSE_PATH = "common/on_action/location_pulses.txt"
MONTH_PULSE_NAME = "earthquake_location_pulse"
MONTH_PULSE_LINE = 23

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
# Playsets
#
# The game loads exactly the enabled mods of one playset, in its order, so
# that list is what ownership is matched against. The reader follows
# pdx-game's (playsets.json next to the mod folder, enabled entries of
# orderedListMods, Windows paths mapped to /mnt); pdx-game is a separate
# pipx venv, so it is copied rather than imported.
# ---------------------------------------------------------------------------

class Playset:
    """A playset's name and its enabled mods as [(name, folder), ...] in load order."""

    def __init__(self, name, mods):
        self.name = name
        self.mods = mods

    @property
    def roots(self):
        return dict(self.mods)


def win_to_wsl(path):
    path = path.replace("\\", "/")
    m = re.match(r"^([A-Za-z]):/(.*)$", path)
    return Path("/mnt/%s/%s" % (m.group(1).lower(), m.group(2))) if m else Path(path)


def mod_display_name(folder):
    """The name in the mod's .metadata/metadata.json, else the folder name."""
    try:
        with open(folder / ".metadata" / "metadata.json", encoding="utf-8-sig") as f:
            name = json.load(f).get("name")
        if name:
            return str(name)
    except (OSError, ValueError):
        pass
    return folder.name


def load_playset(mod_dir, name=None):
    """Read one playset from playsets.json: the named one, else the active one."""
    path = mod_dir.parent / "playsets.json"
    try:
        with open(path, encoding="utf-8-sig") as f:
            sets = json.load(f).get("playsets", [])
    except (OSError, ValueError) as exc:
        fail("cannot read %s: %s" % (path, exc))
    if name:
        found = [ps for ps in sets if ps.get("name") == name]
        if not found:
            found = [ps for ps in sets
                     if str(ps.get("name", "")).lower() == name.lower()]
        if len(found) != 1:
            fail("no playset named %r. Known playsets:\n  %s"
                 % (name, "\n  ".join(str(ps.get("name")) for ps in sets)))
    else:
        found = [ps for ps in sets if ps.get("isActive")]
        if not found:
            fail("no active playset in %s; pass --playset NAME" % path)
    ps = found[0]
    mods = []
    for m in ps.get("orderedListMods", []):
        if not m.get("isEnabled", True) or not m.get("path"):
            continue
        folder = win_to_wsl(m["path"].rstrip("/\\"))
        mods.append((mod_display_name(folder), folder))
    return Playset(ps.get("name"), mods)


# ---------------------------------------------------------------------------
# Mod ownership index
# ---------------------------------------------------------------------------

def build_mod_index(playset):
    """Map a domain-relative script path to the playset mods that ship it.

    The profiler writes paths with the domain stripped, so
    'common/scripted_effects/x.txt' is really '<root>/in_game/common/...'.
    Owners are listed in load order, so the last one is the copy that ran.
    """
    index = defaultdict(list)
    for name, folder in playset.mods:
        for domain in DOMAINS:
            base = folder / domain
            if not base.is_dir():
                continue
            base_str = str(base)
            for dirpath, _dirnames, filenames in os.walk(base):
                rel_dir = os.path.relpath(dirpath, base_str)
                for fname in filenames:
                    rel = fname if rel_dir == "." else os.path.join(rel_dir, fname)
                    owners = index[rel.replace("\\", "/")]
                    if name not in owners:
                        owners.append(name)
    return index


def load_mod_index(playset, refresh=False):
    """Return the ownership index, cached because the walk costs a few seconds.

    The cache file is named for the playset's mod list, so another playset
    (or the same one with mods added, removed, or reordered) never reads it.
    """
    signature = [[name, str(folder)] for name, folder in playset.mods]
    digest = hashlib.blake2b(json.dumps(signature).encode("utf-8"),
                             digest_size=8).hexdigest()
    cache_path = CACHE_DIR / ("mod-index-%s.json" % digest)

    if not refresh:
        try:
            with open(cache_path, encoding="utf-8") as f:
                cached = json.load(f)
            fresh = time.time() - cached.get("built_at", 0) < CACHE_TTL_SECONDS
            if fresh and cached.get("signature") == signature:
                return cached["index"]
        except (OSError, ValueError, KeyError):
            pass

    index = build_mod_index(playset)
    try:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        with open(cache_path, "w", encoding="utf-8") as f:
            json.dump({"built_at": time.time(), "signature": signature,
                       "index": index}, f)
    except OSError:
        pass
    return index


def owners_of(path, index):
    """The mod whose copy of a script path ran, as a one-item list.

    When several loaded mods ship the path, the last in load order wins.
    A path no loaded mod ships is [VANILLA].
    """
    owners = index.get(path)
    if not owners:
        return [VANILLA]
    return [owners[-1]]


# ---------------------------------------------------------------------------
# Source classification
#
# The dump says where time was spent but not what was being done there. We
# read the mod's own script back off disk and label each profiled line by the
# kind of work it performs, so the report can answer "how much of the budget
# goes on writing variables" rather than only "which line is hot".
#
# Only mod script is classified. Vanilla script is loose on disk under the
# game folder and is read to fix line numbers (see engine_line_map), but the
# work and system breakdowns are about the mods.
# ---------------------------------------------------------------------------

# Inside the definitions in these folders, the engine numbers lines from the
# definition's own line counting only lines that hold code: full-line comments
# and blank lines are skipped. It likely keeps these bodies as comment-stripped
# text for $param$ expansion. Checked against loose vanilla files: every other
# folder's rows line up with the file as it is.
CODE_LINE_FOLDERS = ("common/scripted_effects/", "common/scripted_triggers/")


def script_file(path, owner, roots):
    """The copy of a dump path the game ran: the owning mod's, else vanilla's.

    Vanilla includes the DLC folders under game/dlc, which hold script too.
    """
    if owner == VANILLA:
        root = game_root()
        bases = [root] + sorted((root / "dlc").glob("*/"))
    else:
        bases = [roots[owner]] if owner in roots else []
    for base in bases:
        for domain in DOMAINS:
            candidate = base / domain / path
            if candidate.is_file():
                return candidate
    return None


class Script:
    """One script file, read with the shared pdx-utilities tokenizer and parser.

    lines are the file's text lines, definitions are the top-level blocks as
    (name, first line, last line), and code_lines are the lines holding at
    least one token that is not a comment.
    """

    def __init__(self, text):
        self.lines = text.split("\n")
        self.tokens = tokenize(text)
        starts = [0] + [m.end() for m in re.finditer("\n", text)]
        try:
            nodes = parse(self.tokens, text, strict=False, positions=True)
        except ValueError:
            nodes = []
        self.definitions = [
            (node.get("key"), bisect_right(starts, node["_start"]),
             bisect_right(starts, node["_end"] - 1))
            for node in nodes
            if node.get("type") == "node" and isinstance(node.get("val"), list)]
        self.code_lines = sorted({t["line"] for t in self.tokens
                                  if t["type"] != "comment"})

    @classmethod
    def read(cls, file):
        if file is None:
            return None
        try:
            return cls(file.read_text(encoding="utf-8-sig", errors="replace"))
        except OSError:
            return None

    def engine_line_map(self):
        """{dump line: file line} for the code-line numbering of CODE_LINE_FOLDERS.

        The k-th code line of a definition is reported as its first line + k.
        The map stops at the definition's closing brace; lines outside every
        definition keep their own number.
        """
        remap = {}
        for _name, first, last in self.definitions:
            lo = bisect_left(self.code_lines, first)
            hi = bisect_right(self.code_lines, last)
            for k, real in enumerate(self.code_lines[lo:hi]):
                remap[first + k] = real
        return remap


def remap_engine_lines(entries, roots):
    """Move dump lines in CODE_LINE_FOLDERS files onto the real file lines."""
    maps = {}
    for e in entries:
        if not e.path.startswith(CODE_LINE_FOLDERS):
            continue
        if e.path not in maps:
            script = Script.read(script_file(e.path, e.owners[0], roots))
            maps[e.path] = script.engine_line_map() if script else {}
        try:
            n = int(e.line)
        except (TypeError, ValueError):
            continue
        e.line = str(maps[e.path].get(n, n))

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

    def __init__(self, roots):
        # {mod name: folder} for the playset's mods
        self.roots = roots
        self._files = {}
        # {path: [(dump_line, dump_kind, file_text), ...]} for mismatched rows
        self.drift_mismatches = defaultdict(list)

    def _load(self, path, owners):
        key = (path, tuple(owners))
        if key not in self._files:
            script = None
            if owners[0] in self.roots:
                script = Script.read(script_file(path, owners[0], self.roots))
            self._files[key] = self._parse(script) if script else None
        return self._files[key]

    @staticmethod
    def _parse(script):
        lines = script.lines
        # The line whose '{' opened the block a line sits in, taken before
        # that line's own braces, so a closing brace belongs to its opener.
        opened_by = {}
        stack = []
        tokens = iter(script.tokens)
        token = next(tokens, None)
        for i in range(1, len(lines) + 1):
            opened_by[i] = stack[-1] if stack else i
            while token is not None and token["line"] == i:
                if token["type"] == "op" and token["val"] == "{":
                    stack.append(i)
                elif token["type"] == "op" and token["val"] == "}" and stack:
                    stack.pop()
                token = next(tokens, None)
        defined_in = {}
        defined_at = {}
        for name, first, last in script.definitions:
            for i in range(first, last + 1):
                defined_in[i] = name
                defined_at[i] = first
        return {"lines": lines, "opened_by": opened_by,
                "defined_in": defined_in, "defined_at": defined_at}

    @staticmethod
    def _label(text):
        stripped = split_line(text)[0].strip()
        if not stripped:
            return None
        for name, rx in WORK_RULES:
            if rx.search(stripped):
                return name
        return None

    def _check_drift(self, entry, parsed, n):
        """Flag a mismatch when a row's kind lands on a blank or comment line.

        A trigger, effect, or script_value row that resolves to a line with no
        code on it means the dump's line numbers have drifted from the file on
        disk. Line numbers in CODE_LINE_FOLDERS were remapped at load, so a
        hit there is real drift too. We record it but do not fix the offset.
        """
        if entry.kind not in ("trigger", "effect", "script_value",
                              "named_script_value", "script_math"):
            return
        lines = parsed["lines"]
        if not 1 <= n <= len(lines):
            return
        stripped = split_line(lines[n - 1])[0].strip()
        if not stripped or stripped in ("{", "}"):
            self.drift_mismatches[entry.path].append(
                (n, entry.kind, lines[n - 1].rstrip()))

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
        self._check_drift(entry, parsed, n)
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
        return self.owners[0]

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

def game_root():
    return Path(os.environ.get("PDX_GAME_ROOT") or DEFAULT_GAME_ROOT)


def month_pulse_line(playset, index):
    """Line of MONTH_PULSE_NAME in the copy of MONTH_PULSE_PATH the game ran.

    The loaded mod that ships the file wins over vanilla. When no copy is
    readable, the vanilla line is the best guess.
    """
    roots = playset.roots if playset else {}
    for owner in (owners_of(MONTH_PULSE_PATH, index)[0], VANILLA):
        script = Script.read(script_file(MONTH_PULSE_PATH, owner, roots))
        for name, first, _last in (script.definitions if script else ()):
            if name == MONTH_PULSE_NAME:
                return first
    return MONTH_PULSE_LINE


def detect_months(entries, months_from=None, pulse_line=MONTH_PULSE_LINE):
    """Count the game months in a dump. Returns (months, source) or (None, None).

    months_from is a FILE:LINE the user named. Without it, the count comes
    from the vanilla monthly pulse, which every EU5 run fires. The largest
    Call Count among the rows at that line is the month count: the fallback
    event row can be a little lower than the dispatch rows.
    """
    if months_from:
        path, _, line = months_from.rpartition(":")
    else:
        path, line = MONTH_PULSE_PATH, str(pulse_line)
    calls = max((e.calls for e in entries
                 if e.path == path and str(e.line) == line), default=0)
    if calls <= 0:
        return None, None
    return calls, "%s:%s" % (path, line)


def fmt_ms_per_month(seconds, months):
    if not months:
        return ""
    return "%.1f" % (seconds * 1000.0 / months)


def vanilla_overrides(entries):
    """{mod: sorted paths} for dump paths a loaded mod ships over a vanilla file."""
    root = game_root()
    found = defaultdict(set)
    for e in entries:
        if e.owners == [VANILLA] or e.path in found[e.owners[0]]:
            continue
        if any((root / domain / e.path).is_file() for domain in DOMAINS):
            found[e.owners[0]].add(e.path)
    return {mod: sorted(paths) for mod, paths in found.items() if paths}


def build_report(path, entries, rows, unparsed, args, pulse_line=MONTH_PULSE_LINE,
                 playset=None):
    total_self = sum(e.self_time for e in entries)
    total_inclusive = sum(e.total_time for e in entries)
    total_calls = sum(e.calls for e in entries)
    files = {e.path for e in entries}
    months, months_source = detect_months(entries, args.months_from, pulse_line)
    out = []

    stamp = datetime.fromtimestamp(path.stat().st_mtime).strftime("%Y-%m-%d %H:%M")
    out.append("PDX PROFILING: %s" % path.name)
    out.append("Dumped: %s" % stamp)
    if playset:
        out.append("Playset: %s (%s)" % (playset.name, ", ".join(
            name for name, _ in playset.mods) or "no mods"))
    if months:
        out.append("Campaign length: %s months (from %s)" % (fmt_int(months), months_source))
    elif args.months_from:
        out.append("Campaign length: unknown (%s is not in this dump)" % args.months_from)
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
    # Every loaded mod gets a row, so one that cost nothing shows as zero.
    for name, _ in (playset.mods if playset else ()):
        by_owner_self[name] += 0.0
    for e in entries:
        owner = e.owners[0]
        by_owner_self[owner] += e.self_time
        by_owner_calls[owner] += e.calls
        by_owner_files[owner].add(e.path)

    out.append("")
    out.append("SELF TIME BY OWNER")
    table = []
    for owner in sorted(by_owner_self, key=lambda o: -by_owner_self[o]):
        row = [
            short_owner(owner, 44),
            fmt_time(by_owner_self[owner]),
            fmt_pct(by_owner_self[owner], total_self),
            fmt_int(by_owner_calls[owner]),
            str(len(by_owner_files[owner])),
        ]
        if months:
            row.append(fmt_ms_per_month(by_owner_self[owner], months))
        table.append(row)
    headers = ["owner", "self", "%", "calls", "files"]
    aligns = ["<", ">", ">", ">", ">"]
    if months:
        headers.append("ms/mo")
        aligns.append(">")
    print_table(table, headers, aligns, out)
    for mod, paths in sorted(vanilla_overrides(entries).items()):
        out.append("  %s replaces %d vanilla file%s: %s"
                   % (mod, len(paths), "" if len(paths) == 1 else "s",
                      ", ".join(paths[:5]) + (", ..." if len(paths) > 5 else "")))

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
        row = [
            fmt_time(by_file_self[path_name]),
            fmt_pct(by_file_self[path_name], total_self),
            fmt_int(by_file_calls[path_name]),
            path_name,
            short_owner(by_file_owner[path_name]),
        ]
        if months:
            row.insert(3, fmt_ms_per_month(by_file_self[path_name], months))
        table.append(row)
    file_headers = ["self", "%", "calls"]
    file_aligns = [">", ">", ">"]
    if months:
        file_headers.append("ms/mo")
        file_aligns.append(">")
    file_headers += ["file", "owner"]
    file_aligns += ["<", "<"]
    print_table(table, file_headers, file_aligns, out)

    # --- what the work actually is -----------------------------------------
    if not args.no_source:
        sources = SourceIndex(playset.roots if playset else {})
        work_self = defaultdict(float)
        work_calls = defaultdict(int)
        system_self = defaultdict(float)
        system_calls = defaultdict(int)
        system_work = defaultdict(lambda: defaultdict(float))
        # Track per-system definition-line entry for invocation counts
        # Key: system name, value: entry whose line is the definition line
        system_def_entry = {}
        classified = 0.0

        # Build a lookup of entries by (path, line) for definition-line matching
        entry_by_loc = {}
        for e in scope:
            entry_by_loc[(e.path, str(e.line))] = e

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
            # Record the definition-line entry for this system
            if system and system not in system_def_entry:
                parsed = sources._load(e.path, e.owners)
                if parsed:
                    try:
                        n = int(e.line)
                    except (TypeError, ValueError):
                        n = None
                    if n and parsed["defined_at"].get(n) is not None:
                        def_line = parsed["defined_at"][n]
                        def_entry = entry_by_loc.get((e.path, str(def_line)))
                        if def_entry:
                            system_def_entry[system] = def_entry

        # Compute dispatch cost per invocation (change 1)
        # "effect dispatch" lines are the call-site overhead plus the
        # callee definition-line overhead. The mean call-line overhead
        # is the self time of all dispatch-classified rows divided by
        # the call count of those same rows.
        dispatch_self = work_self.get("effect dispatch", 0.0)
        dispatch_calls = work_calls.get("effect dispatch", 0)
        dispatch_us = ((dispatch_self / dispatch_calls) * 1e6
                       if dispatch_calls else 0.0)

        if work_self:
            out.append("")
            out.append("WHAT THE TIME GOES INTO  (mod script only, %s of it read back"
                       " off disk)" % fmt_time(classified))
            if dispatch_calls:
                out.append("  Mean scripted-effect call overhead: %.2f us/call"
                           " (%s self across %s call+definition lines)"
                           % (dispatch_us, fmt_time(dispatch_self),
                              fmt_int(dispatch_calls)))
            table = []
            for work in sorted(work_self, key=lambda w: -work_self[w]):
                calls = work_calls[work]
                us = (work_self[work] / calls) * 1e6 if calls else 0
                row = [
                    fmt_time(work_self[work]),
                    fmt_pct(work_self[work], classified),
                    fmt_int(calls),
                ]
                if work == "effect dispatch":
                    row.append("%.2f us/call" % us)
                else:
                    row.append("")
                row.append(work)
                table.append(row)
            print_table(table, ["self", "%", "calls", "dispatch cost", "work"],
                        [">", ">", ">", ">", "<"], out)
            out.append("  Vanilla is left out: this breakdown covers mod script only.")

            # Drift warnings (change 3)
            drifted_files = set()
            if sources.drift_mismatches:
                out.append("")
                for drift_path in sorted(sources.drift_mismatches):
                    mismatches = sources.drift_mismatches[drift_path]
                    if len(mismatches) < 3:
                        continue
                    first = mismatches[0]
                    out.append("  WARNING: %s has %d line-number mismatches "
                               "(first at line %d: dump says '%s', file has %r)"
                               % (drift_path, len(mismatches),
                                  first[0], first[1],
                                  first[2] if first[2] else "(blank)"))
                    drifted_files.add(drift_path)

            out.append("")
            out.append("TIME BY SYSTEM  (the definition the time sits inside)")
            table = []
            for system in sorted(system_self, key=lambda s: -system_self[s])[:top]:
                parts = sorted(system_work[system].items(), key=lambda kv: -kv[1])
                mix = ", ".join("%s %s" % (fmt_pct(v, system_self[system]), k)
                                for k, v in parts[:3])
                # Change 2: use invocations from definition-line entry
                def_e = system_def_entry.get(system)
                runs = def_e.calls if def_e else 0
                us_per_run = ((system_self[system] / runs) * 1e6
                              if runs else 0.0)
                # Mark drifted definitions as unreliable
                reliable = True
                if def_e:
                    if def_e.path in drifted_files:
                        reliable = False
                runs_str = fmt_int(runs) if runs else "?"
                us_str = "%.1f" % us_per_run if runs else "?"
                if not reliable:
                    runs_str += "*"
                row = [
                    fmt_time(system_self[system]),
                    fmt_pct(system_self[system], classified),
                    runs_str,
                    us_str,
                    system,
                    mix,
                ]
                if months:
                    row.insert(4, fmt_ms_per_month(system_self[system], months))
                table.append(row)
            sys_headers = ["self", "%", "runs", "us/run"]
            sys_aligns = [">", ">", ">", ">"]
            if months:
                sys_headers.append("ms/mo")
                sys_aligns.append(">")
            sys_headers += ["system", "mostly"]
            sys_aligns += ["<", "<"]
            print_table(table, sys_headers, sys_aligns, out)
            if drifted_files:
                out.append("  * per-definition runs/us are unreliable: the dump's line "
                           "numbers have drifted from the file on disk.")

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


def build_json(path, entries, rows, args, playset=None):
    total_self = sum(e.self_time for e in entries)
    by_owner = defaultdict(float)
    for e in entries:
        for owner in e.owners:
            by_owner[owner] += e.self_time
    ranked = sorted(entries, key=lambda e: -e.self_time)[:args.top]
    return json.dumps({
        "file": str(path),
        "playset": playset.name if playset else None,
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

def _per_month_deltas(before, after, months_a, months_b, min_ms):
    """Rank keys by the change in self time per game month.

    before/after map a key to (self seconds, calls). Returns rows of
    (delta ms/mo, ms/mo before, ms/mo after, calls before, calls after, key).
    """
    rows = []
    for key in set(before) | set(after):
        self_a, calls_a = before.get(key, (0.0, 0))
        self_b, calls_b = after.get(key, (0.0, 0))
        ms_a = self_a * 1000.0 / months_a
        ms_b = self_b * 1000.0 / months_b
        if abs(ms_b - ms_a) < min_ms:
            continue
        rows.append((ms_b - ms_a, ms_a, ms_b, calls_a, calls_b, key))
    return rows


def build_compare(path_a, entries_a, path_b, entries_b, args,
                  pulse_lines=(MONTH_PULSE_LINE, MONTH_PULSE_LINE),
                  playsets=(None, None)):
    """Diff two dumps so an optimization can be scored instead of guessed at.

    Dumps of different lengths compare by self time per game month, per file
    and per line. The per-call lists skip rare locations: an event that fired
    a few times has a noisy per-call cost and says little about the change.
    """
    if args.kind:
        needle = args.kind.lower()
        entries_a = [e for e in entries_a if needle in e.kind.lower()]
        entries_b = [e for e in entries_b if needle in e.kind.lower()]
    months_a, source_a = detect_months(entries_a, args.months_from, pulse_lines[0])
    months_b, source_b = detect_months(entries_b, args.months_from, pulse_lines[1])
    a = {(e.kind, e.location): e for e in entries_a}
    b = {(e.kind, e.location): e for e in entries_b}
    self_a = sum(e.self_time for e in entries_a)
    self_b = sum(e.self_time for e in entries_b)
    calls_a = sum(e.calls for e in entries_a)
    calls_b = sum(e.calls for e in entries_b)
    owner_of = {}
    for e in entries_a + entries_b:
        owner_of[e.path] = e.owner_label

    def pct(before, after):
        return 100.0 * (after - before) / before if before else 0.0

    out = []
    out.append("PDX PROFILING COMPARE")
    for label, p, ps in (("before:", path_a, playsets[0]), ("after: ", path_b, playsets[1])):
        out.append("  %s %s%s" % (label, p.name,
                                   "  (playset %s)" % ps.name if ps else ""))
    out.append("")
    out.append("Self time: %s -> %s  (%+.1f%%)"
               % (fmt_time(self_a), fmt_time(self_b), pct(self_a, self_b)))
    out.append("Calls:     %s -> %s  (%+.1f%%)"
               % (fmt_int(calls_a), fmt_int(calls_b), pct(calls_a, calls_b)))

    top = args.top
    if months_a and months_b:
        per_a = self_a * 1000.0 / months_a
        per_b = self_b * 1000.0 / months_b
        out.append("Months:    %s -> %s  (from %s)"
                   % (fmt_int(months_a), fmt_int(months_b),
                      source_a if source_a == source_b else "%s, %s" % (source_a, source_b)))
        out.append("Per month: %.1f ms -> %.1f ms  (%+.1f%%)" % (per_a, per_b, pct(per_a, per_b)))

        def fold(entries, key_fn):
            acc = defaultdict(lambda: [0.0, 0])
            for e in entries:
                slot = acc[key_fn(e)]
                slot[0] += e.self_time
                slot[1] += e.calls
            return {k: tuple(v) for k, v in acc.items()}

        sections = (
            ("FILE", lambda e: e.path, lambda k: (k, owner_of.get(k, VANILLA))),
            ("LINE", lambda e: (e.kind, e.location),
             lambda k: ("%s  %s" % (k[1], k[0]), owner_of.get(k[1].rpartition(":")[0], VANILLA))),
        )
        for label, key_fn, describe in sections:
            rows = _per_month_deltas(fold(entries_a, key_fn), fold(entries_b, key_fn),
                                     months_a, months_b, args.min_ms)
            worse = sorted((r for r in rows if r[0] > 0), key=lambda r: -r[0])[:top]
            better = sorted((r for r in rows if r[0] < 0), key=lambda r: r[0])[:top]
            for title, group in (("REGRESSED", worse), ("IMPROVED", better)):
                out.append("")
                out.append("%s BY %s  (self ms per game month)" % (title, label))
                table = []
                for delta, ms_before, ms_after, c_before, c_after, key in group:
                    where, owner = describe(key)
                    table.append(["%+.2f" % delta, "%.2f" % ms_before, "%.2f" % ms_after,
                                  fmt_int(c_before), fmt_int(c_after), where,
                                  short_owner(owner)])
                print_table(table, ["delta", "before", "after", "calls(b)", "calls(a)",
                                    label.lower(), "owner"],
                            [">", ">", ">", ">", ">", "<", "<"], out)
    else:
        missing = [p.name for p, m in ((path_a, months_a), (path_b, months_b)) if not m]
        out.append("")
        out.append("Months unknown in %s, so the per-month sections are skipped."
                   % ", ".join(missing))
        out.append("Pass --months-from FILE:LINE to name a line that runs once a month.")

    min_us = args.min_delta
    min_calls = args.min_calls
    deltas = []
    for key in set(a) | set(b):
        ea = a.get(key)
        eb = b.get(key)
        # A line that ran in one dump only has no per-call change; the
        # per-month sections show it.
        if ea is None or eb is None or min(ea.calls, eb.calls) < min_calls:
            continue
        us_before, us_after = ea.us_per_call, eb.us_per_call
        if abs(us_after - us_before) < min_us:
            continue
        deltas.append((us_after - us_before, us_before, us_after,
                       ea.calls, eb.calls, key, eb.owner_label))

    worse = sorted((d for d in deltas if d[0] > 0), key=lambda d: -d[0])[:top]
    better = sorted((d for d in deltas if d[0] < 0), key=lambda d: d[0])[:top]
    for title, group in (("REGRESSED PER CALL", worse), ("IMPROVED PER CALL", better)):
        out.append("")
        out.append("%s  (us/call; lines with >= %s calls in each dump)"
                   % (title, fmt_int(min_calls)))
        table = []
        for delta, before, after, c_before, c_after, key, owner in group:
            table.append(["%+.2f" % delta, "%.2f" % before, "%.2f" % after,
                          fmt_int(c_before), fmt_int(c_after), key[0], key[1],
                          short_owner(owner)])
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


# The game overwrites one file every time you dump, so a run that is not
# archived before the next dump is gone. Keep the live file plus five
# generations behind it, oldest dropped, the way the game rotates error.log.

LIVE_DUMP = "profiling_roots.csv"
ARCHIVE_SLOTS = 5
# The game also writes a smaller profiling.csv with the same columns. It holds
# a fraction of the rows and nothing reads it, so rotation clears it out.
STALE_DUMPS = ("profiling.csv", "profiling_before.csv", "profiling_roots_before.csv")


def archive_path(logs_dir, slot):
    return logs_dir / ("profiling_roots.%d.csv" % slot)


def dump_digest(path):
    digest = hashlib.blake2b(digest_size=16)
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.digest()


def same_dump(left, right):
    """True when right already holds this dump, so the run needs no archiving.

    Compares content. Timestamps cannot do this job: copying onto a Windows
    mount rounds the copy's mtime to the whole second, so a fresh archive
    never matches the file it came from.
    """
    if not (left.is_file() and right.is_file()):
        return False
    if left.stat().st_size != right.stat().st_size:
        return False
    try:
        return dump_digest(left) == dump_digest(right)
    except OSError:
        return False


def rotate_dumps(logs_dir):
    """Push the live dump into slot 1, shifting the rest down. Returns a note."""
    if not logs_dir.is_dir():
        return None

    removed = []
    for name in STALE_DUMPS:
        stale = logs_dir / name
        if stale.is_file():
            try:
                stale.unlink()
                removed.append(name)
            except OSError:
                pass

    live = logs_dir / LIVE_DUMP
    if not live.is_file() or same_dump(live, archive_path(logs_dir, 1)):
        return "removed %s" % ", ".join(removed) if removed else None

    oldest = archive_path(logs_dir, ARCHIVE_SLOTS)
    if oldest.is_file():
        try:
            oldest.unlink()
        except OSError:
            return None

    for slot in range(ARCHIVE_SLOTS - 1, 0, -1):
        current = archive_path(logs_dir, slot)
        if current.is_file():
            try:
                current.rename(archive_path(logs_dir, slot + 1))
            except OSError:
                return None

    try:
        shutil.copy2(live, archive_path(logs_dir, 1))
    except OSError:
        return None

    note = "archived %s as %s" % (LIVE_DUMP, archive_path(logs_dir, 1).name)
    if removed:
        note += ", removed %s" % ", ".join(removed)
    return note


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
    # The freshest archive shares its mtime with the live dump, so name the
    # live one outright rather than letting the sort pick between them.
    live = logs_dir / LIVE_DUMP
    if live.is_file():
        return live
    dumps = find_dumps(logs_dir)
    if not dumps:
        fail("no profiling CSV in %s\n"
             "Dump one from the in-game console first." % logs_dir)
    return dumps[0]


def load(path, index, playset=None):
    try:
        entries, rows, unparsed = parse_csv(path)
    except (OSError, ValueError) as exc:
        fail("%s: %s" % (path.name, exc))
    attribute(entries, index)
    remap_engine_lines(entries, playset.roots if playset else {})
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
    parser.add_argument("--min-calls", type=int, default=100, metavar="N",
                        help="compare: leave lines with fewer than N calls in a "
                             "dump out of the per-call lists (default 100)")
    parser.add_argument("--min-ms", type=float, default=0.01, metavar="MS",
                        help="compare: ignore per-month changes below this many "
                             "ms per game month (default 0.01)")
    parser.add_argument("-p", "--playset", action="append", metavar="NAME",
                        help="Attribute rows to this playset's enabled mods, in "
                             "its load order (default: the active playset). "
                             "compare: give it twice for the before and after "
                             "dumps; once applies to both")
    parser.add_argument("--refresh", action="store_true",
                        help="Rebuild the mod ownership index instead of using cache")
    parser.add_argument("--no-source", action="store_true",
                        help="skip reading mod script off disk, which drops "
                             "the work and system breakdowns")
    parser.add_argument("--months-from", metavar="FILE:LINE",
                        help="a line that runs once per game month; its Call "
                             "Count gives the months in the run (default: the "
                             "vanilla %s in %s)" % (MONTH_PULSE_NAME, MONTH_PULSE_PATH))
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

    rotation_note = rotate_dumps(logs_dir)

    if args.file == "list":
        dumps = find_dumps(logs_dir)
        if not dumps:
            print("No profiling CSVs in %s" % logs_dir)
            return 0
        print("Profiling dumps in %s" % logs_dir)
        for p in dumps:
            stamp = datetime.fromtimestamp(p.stat().st_mtime).strftime("%Y-%m-%d %H:%M")
            label = "live" if p.name == LIVE_DUMP else ""
            print("  %-28s %10s KB  %s  %s"
                  % (p.name, fmt_int(p.stat().st_size // 1024), stamp, label))
        if rotation_note:
            print("\n%s" % rotation_note)
        return 0

    names = args.playset or [None]
    if len(names) > (2 if args.file == "compare" else 1):
        fail("--playset is given once (twice for compare: before, after)")
    playsets = {}

    def owners_for(name):
        """(playset, index, month pulse line) for a playset name, built once."""
        if args.no_owners:
            return None, {}, month_pulse_line(None, {})
        if name not in playsets:
            ps = load_playset(mod_dir, name)
            index = load_mod_index(ps, refresh=args.refresh)
            playsets[name] = (ps, index, month_pulse_line(ps, index))
        return playsets[name]

    if args.file == "compare":
        if not args.second or not args.third:
            fail("compare needs two files (before, after)")
        path_a = resolve_dump(args.second, logs_dir)
        path_b = resolve_dump(args.third, logs_dir)
        ps_a, index_a, pulse_a = owners_for(names[0])
        ps_b, index_b, pulse_b = owners_for(names[-1])
        entries_a, _, _ = load(path_a, index_a, ps_a)
        entries_b, _, _ = load(path_b, index_b, ps_b)
        report = build_compare(path_a, entries_a, path_b, entries_b, args,
                               (pulse_a, pulse_b), (ps_a, ps_b))
    else:
        path = resolve_dump(args.file, logs_dir)
        ps, index, pulse_line = owners_for(names[0])
        entries, rows, unparsed = load(path, index, ps)
        report = (build_json(path, entries, rows, args, ps) if args.json
                  else build_report(path, entries, rows, unparsed, args,
                                    pulse_line, ps))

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
