"""The ranked sections sort by blocking self time by default, and by
all-thread self time with --all-threads."""
import argparse
import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
for path in (REPO.parent / "pdx-utilities", REPO):
    sys.path.insert(0, str(path))

from pdx_profiling import cli  # noqa: E402

HEADER = ("File Location;Bottleneck Time;Call Count;Max Time;Min Time;"
          "Self Time;Total Time;Average Time (Inclusive);Average Time (Exclusive)")
# parallel.txt holds the most self time, but worker threads ran it:
# Bottleneck Time is a tenth of Total Time. serial.txt ran on the main thread.
DUMP = [
    "script_value @ common/script_values/parallel.txt:1;0.9;1000;0;0;9.0;9.0;0;0",
    "effect @ common/scripted_effects/serial.txt:1;3.0;100;0;0;2.0;3.0;0;0",
    "effect @ common/scripted_effects/serial.txt:2;1.0;100;0;0;1.0;1.0;0;0",
]


def entries(tmp_path, dump=DUMP):
    p = tmp_path / "profiling_roots.csv"
    p.write_text("\n".join([HEADER] + dump) + "\n")
    found, rows, unparsed = cli.parse_csv(p)
    for e in found:
        e.raw_self = e.self_time
    return p, found, rows, unparsed


def args(**over):
    base = dict(top=20, kind=None, mod=None, mods_only=False, vanilla_only=False,
                path_filter=None, spike=0.01, min_delta=0.01, min_calls=1,
                min_ms=0.0, months_from=None, no_source=True, all_threads=False,
                json=False)
    base.update(over)
    return argparse.Namespace(**base)


def section(report, title):
    """The table rows of the report section whose heading starts with title."""
    lines = report.split("\n")
    start = next(i for i, ln in enumerate(lines) if ln.startswith(title))
    out = []
    for ln in lines[start + 2:]:
        if not ln.startswith("  "):
            break
        out.append(ln)
    return out


def test_thread_class_split(tmp_path):
    _, found, _, _ = entries(tmp_path)
    by = {e.location: e for e in found}
    par = by["common/script_values/parallel.txt:1"]
    assert par.blocking_self == 0 and par.uncertain_self == 0
    ser = by["common/scripted_effects/serial.txt:1"]
    assert ser.blocking_self == 2.0 and ser.blocking_total == 3.0


def test_report_ranks_blocking_time(tmp_path):
    p, found, rows, unparsed = entries(tmp_path)
    report = cli.build_report(p, found, rows, unparsed, args())
    assert "Ranked by blocking time." in report
    files = section(report, "TOP 20 FILES BY BLOCKING SELF TIME")
    assert "serial.txt" in files[0] and "parallel.txt" in files[1]
    # Blocking, uncertain and all-thread self time side by side.
    assert files[0].split()[:3] == ["3.000s", "0", "3.000s"]
    assert files[1].split()[:3] == ["0", "0", "9.000s"]
    lines = section(report, "TOP 20 BY BLOCKING SELF TIME")
    assert "serial.txt:1" in lines[0] and "parallel.txt:1" in lines[-1]
    total = section(report, "TOP 20 BY BLOCKING TOTAL TIME")
    assert "serial.txt:1" in total[0]


def test_report_all_threads(tmp_path):
    p, found, rows, unparsed = entries(tmp_path)
    report = cli.build_report(p, found, rows, unparsed, args(all_threads=True))
    files = section(report, "TOP 20 FILES BY ALL-THREAD SELF TIME")
    assert "parallel.txt" in files[0]


def test_json_ranks_blocking_time(tmp_path):
    p, found, rows, _ = entries(tmp_path)
    d = json.loads(cli.build_json(p, found, rows, args()))
    assert d["ranked_by"] == "blocking_self_time"
    assert d["hotspots"][0]["location"] == "common/scripted_effects/serial.txt:1"
    assert d["hotspots"][-1]["blocking_self_time"] == 0
    assert "blocking_total_time" in d["hotspots"][0]
    d = json.loads(cli.build_json(p, found, rows, args(all_threads=True)))
    assert d["hotspots"][0]["location"] == "common/script_values/parallel.txt:1"


def test_compare_diffs_blocking_time(tmp_path):
    # The parallel file doubles and the serial file grows by half. Blocking
    # time ranks the serial file first, all-thread time the parallel file.
    a_dir, b_dir = tmp_path / "a", tmp_path / "b"
    a_dir.mkdir()
    b_dir.mkdir()
    pa, ea, _, _ = entries(a_dir)
    after = [DUMP[0].replace("0.9;1000;0;0;9.0;9.0", "1.8;2000;0;0;18.0;18.0"),
             DUMP[1].replace("3.0;100;0;0;2.0;3.0", "4.0;100;0;0;3.0;4.0"), DUMP[2]]
    pb, eb, _, _ = entries(b_dir, after)
    # serial.txt:2 runs 100 times in each dump: call those 100 months.
    month = "common/scripted_effects/serial.txt:2"
    report = cli.build_compare(pa, ea, pb, eb, args(months_from=month))
    assert "REGRESSED BY FILE  (blocking self ms per game month)" in report
    worse = section(report, "REGRESSED BY FILE")
    assert len(worse) == 1 and "serial.txt" in worse[0]
    assert "blocking us/call" in report
    report = cli.build_compare(pa, ea, pb, eb,
                               args(months_from=month, all_threads=True))
    worse = section(report, "REGRESSED BY FILE")
    assert "parallel.txt" in worse[0] and "serial.txt" in worse[1]
