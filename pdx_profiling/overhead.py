"""Profiler overhead: the share of each row's self time that is the profiler's own bookkeeping.

Every recorded trigger, effect and script value runs the profiler's enter and
record around its work (EU5 1.4.9: 0x140f3d190 and 0x140f3d3b0). Part of that
cost lands inside the row's own timed window, and part lands in the parent's
window, outside the child's. So:

    script self = dump self - CALL_COST * calls - CHILD_COST * child calls

The dump has no child counts. estimate_child_calls() rebuilds them from the
script text. Against exact counts from a hooked run (see README) the estimate
was off by 2.1% of child calls on a full month.
"""

import bisect
from collections import defaultdict

# Measured on EU5 1.4.9, i5-12600KF, 2026-11-24. calibrate() sets the costs per
# dump within these bounds; the defaults apply when a dump has too few rows.
# CALL_COST: the profiler cost inside a row's own window. Leaf rows read 14-20 ns
# per call.
# CHILD_COST: the profiler cost a child call adds to its parent's window. 62 ns
# in a benchmark with warm caches. 124 ns in the first month of a game, measured
# with time stamp counter stubs at every call site. Hot rows of a 24-month
# game read 70-95 ns, so the cost depends on the cache state.
CALL_COST = 18e-9
CHILD_COST = 124e-9
CALL_COST_RANGE = (10e-9, 20e-9)
CHILD_COST_RANGE = (62e-9, 124e-9)

CMP = {"=", "<", ">", "<=", ">=", "!=", "?=", "=="}
# Kinds on one line, outermost first. Event and on_action kinds are not listed:
# they are siblings on their definition line, not a chain.
PREC = ["effect", "script_math", "named_script_value", "trigger", "script_value"]
ELSE_KEYS = {"trigger_else", "trigger_else_if", "else", "else_if"}
IF_KEYS = {"if", "trigger_if"}
ITERATOR = ("any_", "every_", "ordered_", "random_")
EFFECT_ITERATOR = ("every_", "ordered_", "random_")
MATH_OPS = {"value", "add", "subtract", "multiply", "divide", "modulo", "min", "max", "pow"}
TRIGGER_BLOCKS = {"limit", "trigger", "potential", "allow", "visible", "is_valid", "is_shown",
                  "potential_trigger", "OR", "AND", "NOT", "NOR", "NAND", "or", "and", "not",
                  "nor", "nand"}
LIST_KEYS = {"events", "random_events", "first_valid", "on_actions", "random_on_action",
             "first_valid_on_action"}
CALLABLE_FOLDERS = ("common/scripted_effects/", "common/scripted_triggers/")


class Node:
    """One statement: key, operator and a value or a block."""

    __slots__ = ("line", "key", "val", "kids", "parent", "depth", "items")

    def __init__(self, line, key, parent, depth):
        self.line, self.key, self.parent, self.depth = line, key, parent, depth
        self.val, self.kids, self.items = None, [], []


def parse(tokens):
    """Statement tree from pdx-utilities tokens. Bare list items go to items."""
    toks = [t for t in tokens if t["type"] != "comment"]
    root = Node(0, None, None, -1)
    stack = [root]
    i, n = 0, len(toks)
    while i < n:
        t = toks[i]
        if t["type"] == "op" and t["val"] == "}":
            if len(stack) > 1:
                stack.pop()
            i += 1
            continue
        if t["type"] == "op" and t["val"] == "{":
            node = Node(t["line"], None, stack[-1], len(stack) - 1)
            stack[-1].kids.append(node)
            stack.append(node)
            i += 1
            continue
        if i + 1 < n and toks[i + 1]["type"] == "op" and toks[i + 1]["val"] in CMP:
            node = Node(t["line"], t["val"], stack[-1], len(stack) - 1)
            stack[-1].kids.append(node)
            if i + 2 < n and toks[i + 2]["type"] == "op" and toks[i + 2]["val"] == "{":
                stack.append(node)
            elif i + 2 < n:
                node.val = toks[i + 2]["val"]
            i += 3
            continue
        if t["type"] in ("word", "str"):
            stack[-1].items.append(t["val"])
        i += 1
    return root


def walk(node):
    for k in node.kids:
        yield k
        yield from walk(k)


def _rank(kind):
    return PREC.index(kind) if kind in PREC else -1


class _Line:
    """The rows on one line, grouped by kind.

    outer[kind] is the calls that enter the kind's outermost statement here;
    inner[kind] is the calls of same-kind rows nested inside it on this line.
    Several rows of one kind on a line with one statement are the same
    statement reached from different roots, so they are all outer.
    """

    def __init__(self, rows, nstmts, iterator):
        groups = defaultdict(list)
        for kind, calls, _ in rows:
            groups[kind].append(calls)
        self.kinds = sorted(groups, key=_rank)
        self.outer, self.inner = {}, {}
        for kind, calls in groups.items():
            total = sum(calls)
            if len(calls) > 1 and nstmts > 1:
                # An iterator's inner rows run once per item, so the outer row is the smallest.
                outer = (min if iterator else max)(calls)
                self.outer[kind], self.inner[kind] = outer, total - outer
            else:
                self.outer[kind], self.inner[kind] = total, 0

    @property
    def top(self):
        return self.kinds[0]

    def owner_of(self, block, sub):
        """The kind on this line that owns the block a child line sits in."""
        if sub is not None and sub.key:
            for kind in ("event (%s)" % sub.key, "on_actions (%s)" % sub.key):
                if kind in self.outer:
                    return kind
        key = block.key if block is not None else None
        if key in MATH_OPS and "script_value" in self.outer:
            return "script_value"
        if key in TRIGGER_BLOCKS and "trigger" in self.outer:
            return "trigger"
        return self.top


def estimate_child_calls(rows, read_script):
    """{(kind, path, line): estimated child calls}.

    rows: (kind, path, line, calls, owner) per dump row, line as an int in file
    numbering. read_script(path, owner) returns a cli.Script or None.
    """
    by_file = defaultdict(list)
    for kind, path, line, calls, owner in rows:
        by_file[(path, owner)].append((kind, line, calls))

    files = {}
    callables = set()
    for (path, owner) in by_file:
        script = read_script(path, owner)
        if script is None:
            continue
        files[(path, owner)] = (parse(script.tokens), script.definitions)
        if path.startswith(CALLABLE_FOLDERS):
            callables.update(name.split(":", 1)[-1] for name, _, _ in script.definitions)

    est = defaultdict(float)
    stage_calls = {}                 # on_action list stage row -> its calls
    callee_total = defaultdict(float)  # event or on_action name -> calls of all its rows
    lists = []                       # (stage row key, definition node, list key)

    for (path, owner), (tree, definitions) in files.items():
        defs_at = {first: name for name, first, _ in definitions}
        first_at, stmts_at = {}, defaultdict(list)
        for nd in walk(tree):
            stmts_at[nd.line].append(nd)
            if nd.line not in first_at or nd.depth < first_at[nd.line].depth:
                first_at[nd.line] = nd
        top_nodes = {nd.line: nd for nd in tree.kids}

        # Rows on a line with no statement (a code-line remap that drifted)
        # join the statement line above them as nested rows.
        stmt_lines = sorted(stmts_at)
        on_line = defaultdict(list)
        drifted = set()
        for kind, line, calls in by_file[(path, owner)]:
            home = line
            if line not in stmts_at:
                j = bisect.bisect_left(stmt_lines, line) - 1
                if j >= 0:
                    home = stmt_lines[j]
                    drifted.add(home)
            on_line[home].append((kind, calls, line))
        lines = {}
        for L, rs in on_line.items():
            fa = first_at.get(L)
            iterator = bool(fa and fa.key and fa.key.startswith(ITERATOR))
            lines[L] = _Line(rs, len(stmts_at.get(L, ())) + (L in drifted), iterator)

        def chain_head(p):
            sib = p.parent.kids
            j = sib.index(p) - 1
            while j >= 0 and sib[j].key in ELSE_KEYS:
                j -= 1
            if j >= 0 and sib[j].key in IF_KEYS and sib[j].line in lines:
                return sib[j]
            return None

        def parent_of(nd, L):
            """(line, block node, block below it) of the row a line hangs from.

            else and else_if content hangs from the if row before them.
            """
            if nd is not None and nd.key in ELSE_KEYS and nd.parent is not None:
                head = chain_head(nd)
                if head is not None:
                    return head.line, head, None
            prev = nd
            p = nd.parent if nd else None
            while p is not None and p.line != 0:
                if p.key in ELSE_KEYS and p.parent is not None:
                    head = chain_head(p)
                    if head is not None:
                        return head.line, head, None
                if p.line != L and p.line in lines:
                    return p.line, p, prev
                prev = p
                p = p.parent
            return None, None, None

        for L, ln in lines.items():
            for kind in ln.kinds:
                est[(kind, path, L)] += ln.inner[kind]
            chain = [k for k in ln.kinds if "(" not in k]
            for a, b in zip(chain, chain[1:]):
                est[(a, path, L)] += ln.outer[b]
            if L in defs_at:
                for kind in ln.kinds:
                    if kind.startswith(("event (", "on_actions (")):
                        callee_total[defs_at[L]] += ln.outer[kind] + ln.inner[kind]
                    if kind.startswith("on_actions (") and kind[12:-1] in LIST_KEYS and L in top_nodes:
                        key = (kind, path, L)
                        stage_calls[key] = ln.outer[kind] + ln.inner[kind]
                        lists.append((key, top_nodes[L], kind[12:-1]))
            fa = first_at.get(L)
            P, block, sub = parent_of(fa, L)
            if P is not None:
                owner_kind = lines[P].owner_of(block, sub)
                est[(owner_kind, path, P)] += ln.outer[ln.top]
                # An effect iterator records its limit twice per candidate.
                if (fa is not None and fa.key == "limit" and block is not None and block.key
                        and block.key.startswith(EFFECT_ITERATOR) and owner_kind == "effect"):
                    est[(owner_kind, path, P)] += ln.outer[ln.top]
            # A call of a scripted effect or trigger has the definition's row as its child.
            for s in stmts_at.get(L, ()):
                if s.depth >= 1 and s.key in callables:
                    est[(ln.top, path, L)] += ln.outer[ln.top]

    # An on_action list stage row is the parent of every row of the events and
    # on_actions it lists. A callee listed by several callers is split by the
    # callers' calls.
    callers = defaultdict(list)
    for key, node, list_key in lists:
        for blk in node.kids:
            if blk.key != list_key:
                continue
            names = set()
            for it in [blk] + list(walk(blk)):
                for v in [it.key, it.val] + it.items:
                    if v and v in callee_total:
                        names.add(v)
            for name in names:
                callers[name].append(key)
    for name, keys in callers.items():
        total = sum(stage_calls[k] for k in keys)
        if total:
            for k in keys:
                est[k] += callee_total[name] * stage_calls[k] / total
    return est


def _low(values, share=0.02):
    values = sorted(values)
    return values[int(share * (len(values) - 1))]


def calibrate(rows):
    """(call cost, child cost) in seconds from a dump's (self, calls, child calls) rows.

    A row's self time is at least its profiler cost, so the fastest busy rows
    give the cost: leaf rows for the call cost, rows with a child per call or
    more for the child cost. The 2nd percentile ignores a few rows whose child
    estimate is too high.
    """
    leaves = [t / n for t, n, c in rows if n >= 100000 and c == 0 and t > 0]
    call = _low(leaves) if len(leaves) >= 20 else CALL_COST
    call = min(max(call, CALL_COST_RANGE[0]), CALL_COST_RANGE[1])
    parents = [(t - call * n) / c for t, n, c in rows if n >= 10000 and c >= n]
    child = _low(parents) if len(parents) >= 50 else CHILD_COST
    child = min(max(child, CHILD_COST_RANGE[0]), CHILD_COST_RANGE[1])
    return call, child
