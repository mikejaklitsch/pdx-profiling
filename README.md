# pdx-profiling

> Part of **[pdx-toolkit](https://github.com/mikejaklitsch/pdx-toolkit)**, developer tooling and AI-agent integration for *Europa Universalis V* modding.
>
> **In plain English:** turns the game's 60,000-row profiler dump into a short report by mod and system, with a before/after compare.

Turns EU5's script profiling CSV dump into a short report.

The game writes ~60k rows listing every script location it touched. Most of
them cost nothing. This finds the ones that do, and says which mod owns them.

```bash
pdx-profiling                       # newest dump in the log dir
pdx-profiling list                  # what dumps exist
pdx-profiling -m "GDP and Wages"    # only one mod's locations
pdx-profiling --playset Unified     # dump taken under a playset that is not active now
pdx-profiling compare old.csv new.csv
pdx-profiling compare profiling_roots.1 profiling_roots   # last run vs this one
```

## Install

```bash
pipx install --editable .
pipx inject pdx-profiling --editable ../pdx-utilities
```

It needs Python 3.10 or newer. `pdx_utilities` is the shared
[pdx-utilities](https://github.com/mikejaklitsch/pdx-utilities) package. The
inject line makes edits there reach this tool immediately; a non-editable
install pulls it from GitHub instead. See Configuration for the logs folder.

## Dump history

The game overwrites `profiling_roots.csv` every time you dump, so a run is
gone the moment you take the next one. Every invocation copies the live file
to `profiling_roots.1.csv` first, shifting older copies down to `.5` and
dropping anything past that. Run the tool once after each dump and the
previous five are always there to compare against.

The game also writes a smaller `profiling.csv` holding a fraction of the
rows; nothing reads it, so rotation deletes it.

## Reading the report

**Self time has the profiler's own cost removed.** Every recorded call runs
the profiler's bookkeeping. Part of it lands in the row's own self time, and
part lands in the parent's self time for each child call. The tool subtracts
both: a cost per call, and a cost per child call. The dump has no child
counts, so the tool rebuilds them from the script text. Both costs change with
the machine and the cache state, so the tool calibrates them from each dump's
fastest rows and prints them in the header. `--raw` keeps the dump's numbers.
`--child-counts FILE` takes exact child counts from a hooked run instead of
the estimate (see references/parallelization.md in the EU5 mod tree).

**Self time is the real number.** It is the time spent on a line itself, not
counting anything it called. Self time across every row adds up to the actual
cost of script execution, so a percentage of it means something.

**Blocking time is the part that holds up the game.** Script that runs
serially on the main thread adds its time to the game's wall time directly.
Script that worker threads share mostly does not. The header gives blocking
and uncertain self time next to the total, in seconds and per month, and the
owner table gives each owner's part of both.

So every ranked section ranks by blocking self time by default: the top
lines, the top files, the work and system breakdowns, the top lines by total
time (by blocking total time there) and the per country-month cost. Each
table shows blocking, uncertain and all-thread self time side by side, plus
blocking ms/mo next to ms/mo where months are known. A big file that worker
threads run (building `max_level` values, allow triggers) shows a large self
time but a small blocking time, and ranks low. `--all-threads` ranks by
all-thread self time instead. `--json` ranks its hotspots the same way and
names the order in `ranked_by`.

The dump has two inclusive columns: Total Time adds the time of every thread,
and Bottleneck Time is the part that held up the game. The tool classes each
dump row by Bottleneck / Total:

- **blocking**: the share is 0.45 or more. Serial rows read about 1.0.
- **parallel**: the share is 0.35 or less. Shared rows read 0.05 to 0.3.
- **uncertain**: anything else. The dump rounds times to whole milliseconds,
  so the tool reads each share as a range, and a row under a few ms can fall
  on both sides. Most uncertain time comes from such rows; a few are rows
  with a mixed share.

Rows of effect kinds (`effect`, `event (immediate)`, `event (option)`,
`event (after)`, `on_actions (effect)`) count as blocking when the share is
unclear, because effects always run on one thread. A clear parallel share
still wins: the AI evaluates some interaction and resolution effects on
worker threads, and those rows read about 0.1. Triggers, script values and
script math inside an effect's call chain read as serial and count as
blocking; the same tokens in AI lists, auto_modifiers, building types and
other engine-evaluated places read as parallel.

Profiler times run high (cheap steps up to about 40x real cost), and
Bottleneck Time runs high the same way. Use blocking ms to rank and compare
dumps, not as wall time.

**Total time double counts.** A caller's total includes all of its callees, so
the same microsecond appears at every level of the tree. In the sample dump,
total sums to 236s against 44s of real work. Use it to pick which system to
attack, then switch to self time to find the expensive line inside it.

**Call count predicts the future.** A line costing 0.08 µs but running 1.5
million times is fine today and a problem in a 300-year campaign. The
call-count section exists to surface those before they hurt.

**Slowest single call finds stutter.** Average cost hides a once-a-month effect
that blocks for 130 ms. That is a visible hitch, and it shows up here.

**Work and system answer "what should we do less of".** The dump only records
file and line, so the tool reads the mod's own script back off disk and labels
each profiled line by what it does: arithmetic, writing scratch locals,
conditionals, variable map writes, applying modifiers, and so on. `WHAT THE
TIME GOES INTO` totals those, and `TIME BY SYSTEM` groups the same time under
the scripted effect it sits in, with the mix of work inside each.

Two labels need explaining. **effect dispatch** is the engine entering a
scripted effect and stepping through its block structure, rather than any one
statement in it; a system that is mostly dispatch is being called too often,
not doing anything expensive. The work breakdown prints the dispatch cost per
invocation in microseconds next to the percentage, and a header line gives
the mean call overhead across the whole dump (typically ~0.2 us per call).
**other** is a line no rule matched, and it should stay near zero; if it
grows, a rule is missing.

**runs and us/run in TIME BY SYSTEM.** Each definition's invocation count
comes from the Call Count on its definition line in the dump, not from
summing body rows. `us/run` is the definition's self time divided by that
invocation count, so it answers "how much script time does one call to this
effect cost, including everything inside it?"

**ms/mo (milliseconds per month).** The month count comes from the vanilla
`earthquake_location_pulse` on_action in `common/on_action/location_pulses.txt`,
which the engine fires once per game month in every run. The tool finds its
line in the copy the game ran: a loaded mod's copy first, then vanilla under
`PDX_GAME_ROOT`. `--months-from FILE:LINE` names another once-a-month line.
Tables then show self time for one game month, so dumps of different lengths
compare directly.

**Line numbers in scripted effects and triggers.** Inside a definition in
`common/scripted_effects/` or `common/scripted_triggers/`, the engine numbers
lines from the definition's own line but counts only lines that hold code:
full-line comments and blank lines are skipped. The tool maps those rows back
to the real file line (mod or vanilla copy, whichever ran) when it reads the
dump, so every `path:line` in the report points at the line in the file.
Other folders are numbered as the file is and are left alone.

**Line-drift warnings.** The game records line numbers at load time, but the
file on disk may have changed since. When the tool detects rows whose kind
(trigger, effect, script_value) lands on a blank or comment-only line in the
current file, it prints a warning naming the file and the number of
mismatches. Per-definition `runs` and `us/run` values from drifted files are
marked with `*` to flag them as unreliable. File-level totals are unaffected.

Vanilla is left out of the work and system breakdowns, which cover mod
script only. Vanilla script is loose on disk under the game folder (and
`game/dlc/`), and the tool does read it to fix line numbers. Mod lines are
read from the copy the playset loaded, so another mod's override of the same
file is never read.

## Ownership

Rows are attributed only to the mods the game loaded: the enabled mods of a
playset, read from `playsets.json` next to the mod folder. The default is the
active playset. A dump taken under another playset needs `--playset NAME`,
since the active one may have changed since. Local and Workshop mods both
work, at the paths the playset records.

The profiler writes paths with the domain stripped:
`common/scripted_effects/x.txt` really lives at `<mod>/in_game/common/...`
(or `main_menu/`, `loading_screen/`). The tool walks those folders of each
loaded mod and matches paths against them. Anything unclaimed is vanilla.

When several loaded mods ship the same path, the last one in load order is
the copy that ran, and it gets the time. Every loaded mod gets a row in the
owner table, even at zero. A note under the table names the profiled files a
mod ships over a vanilla file of the same path.

The walk takes a few seconds, so it is cached for an hour under
`~/.cache/pdx-profiling/`, one file per playset mod list, so switching
playsets never reads another playset's index. Pass `--refresh` after adding
files to a mod, or `--no-owners` to skip attribution entirely.

Removing the profiler's cost needs the text of every profiled script file,
mod and vanilla. Reading them off the Windows drives is slow, so the tool keeps
what it needs from each file in `~/.cache/pdx-profiling/scripts.pickle`. A
file is read again when its size or modification time changes. `--refresh`
rebuilds this cache too.

## Comparing two dumps

The header gives self, blocking and uncertain time before and after, and per
month with the change in ms. `compare` then ranks what got worse and what got
better in three views:

- **By file** and **by line**, in blocking self ms per game month. These are
  the main numbers. Dumps of different lengths compare correctly, and a line
  that ran in one dump only still shows.
- **Per call**, in blocking us/call, for lines that ran at least
  `--min-calls` times (default 100) in both dumps. A rare event has a noisy
  per-call cost, so the floor keeps one-off calls out of this list.

`--all-threads` diffs all-thread self time in these views instead.

Give `--playset` twice when the dumps were taken under different playsets
(`compare a.csv b.csv --playset SUL --playset Unified`); once applies to both.

When a dump has no month count, the per-month views are skipped and the
report says which dump is missing it. The same save and the same game dates
still give the cleanest comparison.

## Options

| Flag | Effect |
|------|--------|
| `-n, --top N` | Rows per section (default 20) |
| `-m, --mod NAME` | Only locations whose owning mod matches NAME |
| `--mods-only` / `--vanilla-only` | Split mod work from vanilla work |
| `-f, --file-filter SUBSTR` | Only paths containing SUBSTR |
| `--spike SECONDS` | Slowest-single-call threshold (default 0.01) |
| `--min-delta US` | `compare`: ignore per-call changes below this many us/call (default 0.01) |
| `--min-calls N` | `compare`: per-call lists skip lines with fewer than N calls in a dump (default 100) |
| `--min-ms MS` | `compare`: ignore per-month changes below this many ms (default 0.01) |
| `-p, --playset NAME` | Attribute to this playset's mods in its load order (default: the active playset). `compare`: twice for before, after |
| `--refresh` | Rebuild the mod ownership index and the script cache |
| `--no-owners` | Skip attribution |
| `--no-source` | Skip reading mod script off disk, dropping the work and system breakdowns |
| `--months-from FILE:LINE` | A line that runs once per game month; its Call Count gives the months in the run (default: vanilla `earthquake_location_pulse`) |
| `--all-threads` | Rank and compare by all-thread self time, not blocking self time |
| `--json` | Machine-readable output |
| `-o, --output PATH` | Also write the report to a file |

## Configuration

Reads `logs_dir` from `~/.config/pdx-logs.json` so it stays in step with
`pdx-logs`. Override either path with `$PDX_LOG_DIR` and `$PDX_MOD_DIR`, or
with `logs_dir` / `mod_dir` in `~/.config/pdx-profiling.json`.

Exit codes: 0 = report produced, 2 = tool failure.
