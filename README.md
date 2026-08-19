# pdx-profiling

Turns EU5's script profiling CSV dump into a short report.

The game writes ~60k rows listing every script location it touched. Most of
them cost nothing. This finds the ones that do, and says which mod owns them.

```bash
pdx-profiling                       # newest dump in the log dir
pdx-profiling list                  # what dumps exist
pdx-profiling -m "GDP and Wages"    # only one mod's locations
pdx-profiling compare old.csv new.csv
```

## Reading the report

**Self time is the real number.** It is the time spent on a line itself, not
counting anything it called. Self time across every row adds up to the actual
cost of script execution, so a percentage of it means something.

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
not doing anything expensive. **other** is a line no rule matched, and it
should stay near zero; if it grows, a rule is missing.

Vanilla is never labelled, because the game ships its script inside archives
and there is no line on disk to read. Note also that ownership comes from what
is *deployed*, not what is *enabled*: a path shipped by a mod you have turned
off is really vanilla running, and it will be labelled with that mod's name.
Use `-m` to scope the breakdown to the mod you actually care about.

## Ownership

The profiler writes paths with the domain stripped:
`common/scripted_effects/x.txt` really lives at `<mod>/in_game/common/...`. The
tool walks the deployed mod roots (not `.dev-mods`, which is what you edit
rather than what the game loaded) and matches paths against them. Anything
unclaimed is vanilla.

The walk takes a few seconds, so it is cached for an hour under
`~/.cache/pdx-profiling/`. Pass `--refresh` after adding or deploying a mod,
or `--no-owners` to skip attribution entirely.

When several enabled mods ship the same path, only the last one in load order
actually ran, and the dump does not record which. Those files are listed in
their own section and counted against every claimant, so the owner percentages
can add up to more than 100. That is deliberate: an inflated number you can see
beats a confident one that is wrong.

## Comparing two dumps

`compare` diffs self time per location and ranks what got worse and what got
better. It is only meaningful if both dumps cover the same amount of game time
from the same save; otherwise the totals move for reasons unrelated to your
change. The report says so every time, because it is easy to forget.

## Options

| Flag | Effect |
|------|--------|
| `-n, --top N` | Rows per section (default 20) |
| `-m, --mod NAME` | Only locations whose owning mod matches NAME |
| `--mods-only` / `--vanilla-only` | Split mod work from vanilla work |
| `-f, --file-filter SUBSTR` | Only paths containing SUBSTR |
| `--spike SECONDS` | Slowest-single-call threshold (default 0.01) |
| `--min-delta SECONDS` | `compare`: ignore changes below this (default 0.005) |
| `--refresh` | Rebuild the mod ownership index |
| `--no-owners` | Skip attribution |
| `--no-source` | Skip reading mod script off disk, dropping the work and system breakdowns |
| `--json` | Machine-readable output |
| `-o, --output PATH` | Also write the report to a file |

## Configuration

Reads `logs_dir` from `~/.config/pdx-logs.json` so it stays in step with
`pdx-logs`. Override either path with `$PDX_LOG_DIR` and `$PDX_MOD_DIR`, or
with `logs_dir` / `mod_dir` in `~/.config/pdx-profiling.json`.

Exit codes: 0 = report produced, 2 = tool failure.
