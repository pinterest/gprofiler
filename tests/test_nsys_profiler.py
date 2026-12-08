#
# Copyright (C) 2026 Intel Corporation / Pinterest
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#    http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
#
"""Unit tests for gprofiler.profilers.nsys (no GPU / nsys required)."""

from __future__ import annotations

import os
from pathlib import Path
from unittest import mock

import pytest

from gprofiler.profilers.nsys import (
    _NsysLaunchTarget,
    _csv_to_collapsed,
    _export_stats_csv,
    _parse_trace_csv,
    _pull_launch_outputs,
    _workload_env,
    callchains_to_collapsed,
    collect_nsys_adhoc_html,
    find_nsys,
    generate_nsys_timeline_html,
    host_nsys_argv,
    load_callchains_from_sqlite,
    gpu_metrics_counters_available,
    nsys_gpu_metrics_args,
    nsys_gpu_metrics_frequency,
    NSYS_EXPORT_TIMEOUT_SEC,
    NSYS_GPU_HTML_WAIT_SEC,
    nsys_stats_to_collapsed,
    nsys_trace_to_timeline_events,
    list_nsys_sessions,
    parse_nsys_sessions_list,
    reset_nsys_launch_session,
    reset_nsys_sessions_cache,
    resolve_nsys_session_name,
    run_nsys_capture,
    without_nsys_perf_event_tags,
)


KERN_CSV = """Time (%),Total Time (ns),Instances,Avg (ns),Med (ns),Min (ns),Max (ns),StdDev (ns),Name
100.0,28918591,5,5783718.2,5780070.0,5777126,5797542,8313.1,"burn(float *, int, int)"
"""

API_CSV = """Time (%),Total Time (ns),Num Calls,Avg (ns),Med (ns),Min (ns),Max (ns),StdDev (ns),Name
81.2,131012864,1,131012864.0,131012864.0,131012864,131012864,0.0,cudaMalloc
17.9,28943134,5,5788626.8,5785451.0,5783190,5801941,7724.7,cudaDeviceSynchronize
"""

GPU_TRACE_CSV = (
    "Start (ns),Duration (ns),CorrId,GrdX,GrdY,GrdZ,BlkX,BlkY,BlkZ,Reg/Trd,"
    "StcSMem (MB),DymSMem (MB),Bytes (MB),Throughput (MBps),SrcMemKd,DstMemKd,Device,Ctx,Strm,Name\n"
    '1000,5000,101,160,1,1,256,1,1,32,0.000,0.000,,,,,NVIDIA A10G (0),1,7,"burn(float *, int, int)"\n'
    '9000,4000,102,160,1,1,256,1,1,32,0.000,0.000,,,,,NVIDIA A10G (0),1,7,"burn(float *, int, int)"\n'
)

API_TRACE_CSV = """Start (ns),Duration (ns),Name,Result,CorrID,Pid,Tid,T-Pri,Thread Name
500,300,cudaLaunchKernel,0,101,4242,4242,20,python3
8600,250,cudaLaunchKernel,0,102,4242,4242,20,python3
14000,2000,cudaDeviceSynchronize,0,103,4242,4242,20,python3
"""


def test_csv_to_collapsed_kern():
    collapsed = _csv_to_collapsed(KERN_CSV, "gpu;nsys;cuda_kernel")
    assert collapsed is not None
    assert "gpu;nsys;cuda_kernel;burn(float *, int, int)" in collapsed
    # weight = 28918591 // 1000
    assert collapsed.split()[-1] == "28918"


def test_csv_to_collapsed_api():
    collapsed = _csv_to_collapsed(API_CSV, "gpu;nsys;cuda_api")
    assert collapsed is not None
    lines = collapsed.splitlines()
    assert len(lines) == 2
    assert "cudaMalloc" in lines[0]
    assert "cudaDeviceSynchronize" in lines[1]


def test_find_nsys_explicit(tmp_path: Path):
    fake = tmp_path / "nsys"
    fake.write_text("#!/bin/sh\n")
    fake.chmod(0o755)
    found = find_nsys(str(fake))
    assert found is not None
    assert found.name == "nsys"


def test_find_nsys_missing_falls_through_to_path(monkeypatch, tmp_path: Path):
    # Invalid explicit path should not block discovery of a real nsys on PATH.
    monkeypatch.setenv("PATH", str(tmp_path))  # empty PATH dir
    monkeypatch.delenv("NSYS_PATH", raising=False)
    # With no PATH hit and a nonsense explicit path, still may find /opt installs —
    # assert only that an explicitly *valid* missing path doesn't crash.
    result = find_nsys("/nonexistent/nsys-binary-xyz")
    # Either None (no system nsys) or a real install — never raises.
    assert result is None or result.name == "nsys"


def test_find_nsys_prefers_explicit(tmp_path: Path):
    fake = tmp_path / "nsys"
    fake.write_text("#!/bin/sh\n")
    fake.chmod(0o755)
    found = find_nsys(str(fake))
    assert found is not None
    assert found == fake.resolve()


def test_workload_env_restores_original_ld_library_path(monkeypatch):
    # PyInstaller bundle sets LD_LIBRARY_PATH to its own libs and saves the
    # pre-launch value in *_ORIG. The spawned workload must get the original.
    monkeypatch.setenv("LD_LIBRARY_PATH", "/tmp/_MEIxxxx")
    monkeypatch.setenv("LD_LIBRARY_PATH_ORIG", "/usr/lib/x86_64-linux-gnu")
    env = _workload_env()
    assert env["LD_LIBRARY_PATH"] == "/usr/lib/x86_64-linux-gnu"
    assert "LD_LIBRARY_PATH_ORIG" not in env


def test_workload_env_empty_orig_unsets_var(monkeypatch):
    # When *_ORIG is empty, the var was unset before the bundle ran: unset it.
    monkeypatch.setenv("LD_LIBRARY_PATH", "/tmp/_MEIxxxx")
    monkeypatch.setenv("LD_LIBRARY_PATH_ORIG", "")
    env = _workload_env()
    assert "LD_LIBRARY_PATH" not in env


def test_workload_env_noop_without_orig(monkeypatch):
    # Not running under PyInstaller (no *_ORIG, no _MEI): leave the env as-is.
    monkeypatch.setenv("LD_LIBRARY_PATH", "/keep/this")
    monkeypatch.delenv("LD_LIBRARY_PATH_ORIG", raising=False)
    env = _workload_env()
    assert env["LD_LIBRARY_PATH"] == "/keep/this"


def test_workload_env_strips_mei_when_no_orig(monkeypatch):
    # No *_ORIG saved, but LD_LIBRARY_PATH carries a PyInstaller _MEI bundle dir:
    # drop the bundle path, keep the rest so the child finds system libs.
    monkeypatch.delenv("LD_LIBRARY_PATH_ORIG", raising=False)
    monkeypatch.setenv("LD_LIBRARY_PATH", "/tmp/_MEIabc123:/usr/lib/x86_64-linux-gnu")
    env = _workload_env()
    assert env["LD_LIBRARY_PATH"] == "/usr/lib/x86_64-linux-gnu"


def test_workload_env_unsets_when_only_mei(monkeypatch):
    monkeypatch.delenv("LD_LIBRARY_PATH_ORIG", raising=False)
    monkeypatch.setenv("LD_LIBRARY_PATH", "/tmp/_MEIabc123")
    env = _workload_env()
    assert "LD_LIBRARY_PATH" not in env


def test_nsys_stats_to_collapsed_uses_kern(tmp_path: Path, monkeypatch):
    import sqlite3

    nsys = tmp_path / "nsys"
    nsys.write_text("#!/bin/sh\n")
    nsys.chmod(0o755)
    rep = tmp_path / "cap.nsys-rep"
    rep.write_bytes(b"fake")
    seen = []

    def fake_run(cmd, **kwargs):
        seen.append(list(cmd))
        assert "stats" not in cmd
        out = Path(cmd[cmd.index("--output") + 1])
        con = sqlite3.connect(out)
        con.executescript(
            """
            CREATE TABLE StringIds (id INTEGER PRIMARY KEY, value TEXT);
            CREATE TABLE CUPTI_ACTIVITY_KIND_KERNEL (
                start INTEGER, end INTEGER, demangledName INTEGER
            );
            INSERT INTO StringIds VALUES (1, 'burn(float *, int, int)');
            INSERT INTO CUPTI_ACTIVITY_KIND_KERNEL VALUES
                (0, 20000000, 1), (20000000, 28918591, 1);
            """
        )
        con.commit()
        con.close()
        return mock.Mock(returncode=0, stdout=b"ok")

    monkeypatch.setattr("gprofiler.profilers.nsys.subprocess.run", fake_run)
    collapsed = nsys_stats_to_collapsed(nsys, rep, tmp_path / "work")
    assert collapsed is not None
    assert "cuda_kernel;burn" in collapsed
    assert collapsed.split()[-1] == "28918"
    tables = seen[0][seen[0].index("--tables") + 1]
    assert tables == "CUPTI_ACTIVITY_KIND_KERNEL,StringIds"


def test_parse_trace_csv_gpu():
    events = _parse_trace_csv(GPU_TRACE_CSV, "gpu")
    assert len(events) == 2
    first = events[0]
    assert first["start"] == 1000
    assert first["dur"] == 5000
    assert first["corr"] == 101
    assert first["name"] == "burn(float *, int, int)"
    assert first["lane"] == "GPU NVIDIA A10G (0) stream 7"


def test_parse_trace_csv_api():
    events = _parse_trace_csv(API_TRACE_CSV, "api")
    assert len(events) == 3
    launch = events[0]
    assert launch["name"] == "cudaLaunchKernel"
    assert launch["corr"] == 101
    assert launch["lane"] == "CPU pid 4242 tid 4242"


def test_parse_trace_csv_missing_columns():
    assert _parse_trace_csv("Foo,Bar\n1,2\n", "gpu") == []
    assert _parse_trace_csv("", "api") == []


def test_generate_timeline_html_links_corrid():
    events = {
        "gpu": _parse_trace_csv(GPU_TRACE_CSV, "gpu"),
        "api": _parse_trace_csv(API_TRACE_CSV, "api"),
    }
    html = generate_nsys_timeline_html(events)
    assert html is not None
    assert html.startswith("<!DOCTYPE html>")
    # CPU lanes listed before GPU lanes; both present
    assert "CPU pid 4242 tid 4242" in html
    assert "GPU NVIDIA A10G (0) stream 7" in html
    # kernel + API names present exactly once each (name table dedup)
    assert html.count("burn(float *, int, int)") == 1
    assert html.count("cudaLaunchKernel") == 1
    # correlation ids embedded for CPU<->GPU linking
    assert "101" in html and "102" in html
    # no external assets — must render standalone in the Studio iframe
    assert "http://" not in html and "https://" not in html
    # auto-zoom on load + density shading for sub-pixel events
    assert "initView()" in html
    assert "Full span" in html
    assert "density" in html


def test_generate_timeline_html_empty():
    assert generate_nsys_timeline_html({"gpu": [], "api": []}) is None


def test_nsys_trace_to_timeline_events(tmp_path: Path, monkeypatch):
    nsys = tmp_path / "nsys"
    nsys.write_text("#!/bin/sh\n")
    nsys.chmod(0o755)
    rep = tmp_path / "cap.nsys-rep"
    rep.write_bytes(b"fake")

    def fake_run(cmd, **kwargs):
        out_prefix = Path(cmd[cmd.index("-o") + 1])
        report = next(a for a in cmd if a.startswith("--report=")).split("=", 1)[1]
        csv_text = GPU_TRACE_CSV if report == "cuda_gpu_trace" else API_TRACE_CSV
        Path(str(out_prefix) + f"_{report}.csv").write_text(csv_text)
        return mock.Mock(returncode=0, stdout=b"ok")

    monkeypatch.setattr("gprofiler.profilers.nsys.subprocess.run", fake_run)
    events = nsys_trace_to_timeline_events(nsys, rep, tmp_path / "work")
    assert events is not None
    assert len(events["gpu"]) == 2
    assert len(events["api"]) == 3


def _make_callchain_sqlite(path: Path, with_tables: bool = True) -> None:
    """Build a minimal nsys-shaped SQLite export with two API calls sharing a callchain."""
    import sqlite3

    conn = sqlite3.connect(path)
    if with_tables:
        conn.executescript(
            """
            CREATE TABLE StringIds (id INTEGER PRIMARY KEY, value TEXT);
            CREATE TABLE CUDA_CALLCHAINS (id INTEGER, symbol INTEGER, module INTEGER, stackDepth INTEGER);
            CREATE TABLE CUPTI_ACTIVITY_KIND_RUNTIME (correlationId INTEGER, callchainId INTEGER);
            INSERT INTO StringIds VALUES
                (1, 'cudaLaunchKernel'), (2, '/usr/lib/libcudart.so'),
                (3, 'at::native::gemm_launch'), (4, '/usr/lib/libtorch_cuda.so'),
                (5, 'main'), (6, '/usr/bin/python3');
            INSERT INTO CUDA_CALLCHAINS VALUES
                (10, 1, 2, 0), (10, 3, 4, 1), (10, 5, 6, 2),
                (11, 5, 6, 0);
            INSERT INTO CUPTI_ACTIVITY_KIND_RUNTIME VALUES (101, 10), (102, 10), (103, 11);
            """
        )
    else:
        conn.execute("CREATE TABLE unrelated (x INTEGER)")
    conn.commit()
    conn.close()


def test_callchains_to_collapsed_nests_host_frames_over_the_kernel():
    gpu = [{"name": "gemm_fma", "dur": 5_000_000, "corr": 101}]
    stacks = [[
        "cudaLaunchKernel (/usr/lib/libcudart.so)",
        "launch_gemm_kernel (/opt/cuda_deep)",
        "gemm_mainloop (/opt/cuda_deep)",
        "transformer_block (/opt/cuda_deep)",
        "train_step (/opt/cuda_deep)",
    ]]
    text = callchains_to_collapsed(gpu, {101: 0}, stacks)
    assert text == (
        "gpu;nsys;cuda_kernel;train_step;transformer_block;gemm_mainloop;"
        "launch_gemm_kernel;gemm_fma 5000"
    )


def test_load_callchains_from_sqlite(tmp_path: Path):
    db = tmp_path / "cap.sqlite"
    _make_callchain_sqlite(db)
    corr_to_stack, stacks = load_callchains_from_sqlite(db)
    # 101 and 102 share callchain 10 → same deduped stack index
    assert corr_to_stack[101] == corr_to_stack[102]
    assert corr_to_stack[103] != corr_to_stack[101]
    assert len(stacks) == 2
    shared = stacks[corr_to_stack[101]]
    # innermost first, "symbol (module)" format, ordered by stackDepth
    assert shared == [
        "cudaLaunchKernel (/usr/lib/libcudart.so)",
        "at::native::gemm_launch (/usr/lib/libtorch_cuda.so)",
        "main (/usr/bin/python3)",
    ]


def test_load_callchains_missing_tables_is_empty(tmp_path: Path):
    db = tmp_path / "no_chains.sqlite"
    _make_callchain_sqlite(db, with_tables=False)
    assert load_callchains_from_sqlite(db) == ({}, [])


def test_load_callchains_corrupt_file_is_empty(tmp_path: Path):
    db = tmp_path / "corrupt.sqlite"
    db.write_bytes(b"not a sqlite file at all")
    assert load_callchains_from_sqlite(db) == ({}, [])


def test_run_nsys_capture_backtraces_flags(tmp_path: Path, monkeypatch):
    nsys = tmp_path / "nsys"
    nsys.write_text("#!/bin/sh\n")
    nsys.chmod(0o755)
    seen_cmds = []

    def fake_run(cmd, **kwargs):
        seen_cmds.append(cmd)
        Path(str(cmd[cmd.index("-o") + 1]) + ".nsys-rep").write_bytes(b"fake")
        return mock.Mock(returncode=0, stdout=b"ok")

    monkeypatch.setattr("gprofiler.profilers.nsys.subprocess.run", fake_run)

    run_nsys_capture(nsys, tmp_path / "a" / "cap", duration_sec=5)
    assert "-s" in seen_cmds[0] and seen_cmds[0][seen_cmds[0].index("-s") + 1] == "none"
    assert not any(a.startswith("--cudabacktrace") for a in seen_cmds[0])

    run_nsys_capture(nsys, tmp_path / "b" / "cap", duration_sec=5, backtraces=True)
    cmd = seen_cmds[1]
    assert cmd[cmd.index("-s") + 1] == "process-tree"
    assert cmd[cmd.index("-b") + 1] == "dwarf"
    assert "--cudabacktrace=kernel" in cmd


def test_run_nsys_capture_bounds_workload_by_duration(tmp_path: Path, monkeypatch):
    nsys = tmp_path / "nsys"
    seen_cmds = []

    def fake_run(cmd, **kwargs):
        seen_cmds.append(cmd)
        Path(str(cmd[cmd.index("-o") + 1]) + ".nsys-rep").write_bytes(b"fake")
        return mock.Mock(returncode=0, stdout=b"ok")

    monkeypatch.setattr("gprofiler.profilers.nsys.subprocess.run", fake_run)

    run_nsys_capture(nsys, tmp_path / "cap", duration_sec=7, workload_cmd=["/gpu/cuda_burn", "600"])
    cmd = seen_cmds[0]
    assert cmd[cmd.index("--duration") + 1] == "7"
    assert cmd.index("--duration") < cmd.index("/gpu/cuda_burn")
    assert cmd[-2:] == ["/gpu/cuda_burn", "600"]


@pytest.mark.parametrize("returncode", [143, 3])
def test_run_nsys_capture_keeps_report_on_workload_exit_code(tmp_path: Path, monkeypatch, returncode: int):
    nsys = tmp_path / "nsys"

    def fake_run(cmd, **kwargs):
        Path(str(cmd[cmd.index("-o") + 1]) + ".nsys-rep").write_bytes(b"fake")
        return mock.Mock(returncode=returncode, stdout=b"ok")

    monkeypatch.setattr("gprofiler.profilers.nsys.subprocess.run", fake_run)

    rep = run_nsys_capture(nsys, tmp_path / "cap", duration_sec=5)
    assert rep == tmp_path / "cap.nsys-rep"


def test_summarize_event_csv_sums_by_name_and_merges_shared_strings(tmp_path: Path):
    import sqlite3

    from gprofiler.utils.nsys_kernel_summary import KERNEL_NAME_ID_COLUMN, KERNEL_TABLE, summarize_event_csv

    db = tmp_path / "kern.sqlite"
    con = sqlite3.connect(db)
    con.executescript(
        """
        CREATE TABLE StringIds (id INTEGER PRIMARY KEY, value TEXT);
        CREATE TABLE CUPTI_ACTIVITY_KIND_KERNEL (
            start INTEGER, end INTEGER, demangledName INTEGER
        );
        INSERT INTO StringIds VALUES (1, 'gemm'), (2, 'gemm');
        INSERT INTO CUPTI_ACTIVITY_KIND_KERNEL VALUES (0, 10, 1), (10, 25, 2);
        """
    )
    con.commit()
    con.close()

    text = summarize_event_csv(db, KERNEL_TABLE, KERNEL_NAME_ID_COLUMN)
    assert text is not None
    assert "Total Time (ns),Instances,Name" in text
    assert "25,2,gemm" in text.replace(" ", "")


def test_summarize_event_csv_missing_table(tmp_path: Path):
    import sqlite3

    from gprofiler.utils.nsys_kernel_summary import summarize_event_csv

    db = tmp_path / "empty.sqlite"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE StringIds (id INTEGER PRIMARY KEY, value TEXT)")
    con.commit()
    con.close()
    assert summarize_event_csv(db, "CUPTI_ACTIVITY_KIND_KERNEL", "demangledName") is None


def test_export_stats_csv_ignores_previous_capture_csv(tmp_path: Path, monkeypatch):
    rep = tmp_path / "gprofiler_nsys_capture.nsys-rep"
    rep.write_bytes(b"fake")
    (tmp_path / "gpu_trace_cuda_gpu_trace.csv").write_text("Start (ns),Name\n1,stale_kernel\n")
    monkeypatch.setattr(
        "gprofiler.profilers.nsys.subprocess.run",
        lambda cmd, **kwargs: mock.Mock(returncode=0, stdout=b"no data"),
    )

    assert _export_stats_csv(tmp_path / "nsys", rep, tmp_path, "cuda_gpu_trace", tmp_path / "gpu_trace") is None


def test_gpu_html_wait_covers_yu_worst_case():
    # A 60s capture used to wait max(60, duration + 120) == 180s and uploaded the
    # CPU flamegraph while the kernel summary was still running. Yu's longest
    # completed path was 1080s: the kernel export hit its 900s timeout, then the
    # runtime fallback took 161s. The kernel summary itself finished in 749s.
    assert NSYS_GPU_HTML_WAIT_SEC == 18 * 60
    assert NSYS_GPU_HTML_WAIT_SEC >= NSYS_EXPORT_TIMEOUT_SEC + 161


def test_without_nsys_perf_event_tags_copies_and_strips():
    run_args = {"perf_events": "cycles,nsys-cuda,nsys-timeline,nsys-stacks", "enable_nsys": True}
    metadata = {"hostname": "gpu-host", "run_arguments": run_args}

    stripped = without_nsys_perf_event_tags(metadata)

    assert stripped["run_arguments"]["perf_events"] == "cycles"
    assert stripped["run_arguments"]["enable_nsys"] is True
    assert metadata["run_arguments"]["perf_events"] == "cycles,nsys-cuda,nsys-timeline,nsys-stacks"


@pytest.mark.parametrize("metadata", [{"hostname": "h"}, {"run_arguments": {"perf_events": None}}])
def test_without_nsys_perf_event_tags_noop_without_events(metadata):
    assert without_nsys_perf_event_tags(metadata) is metadata


def test_run_nsys_capture_nonzero_without_report_fails(tmp_path: Path, monkeypatch):
    nsys = tmp_path / "nsys"
    monkeypatch.setattr(
        "gprofiler.profilers.nsys.subprocess.run",
        lambda cmd, **kwargs: mock.Mock(returncode=1, stdout=b"failed"),
    )

    assert run_nsys_capture(nsys, tmp_path / "cap", duration_sec=5) is None


def test_nsys_trace_to_timeline_events_with_stacks(tmp_path: Path, monkeypatch):
    nsys = tmp_path / "nsys"
    nsys.write_text("#!/bin/sh\n")
    nsys.chmod(0o755)
    rep = tmp_path / "cap.nsys-rep"
    rep.write_bytes(b"fake")
    work = tmp_path / "work"
    work.mkdir()

    def fake_run(cmd, **kwargs):
        if "export" in cmd:
            _make_callchain_sqlite(Path(cmd[cmd.index("--output") + 1]))
        else:
            out_prefix = Path(cmd[cmd.index("-o") + 1])
            report = next(a for a in cmd if a.startswith("--report=")).split("=", 1)[1]
            csv_text = GPU_TRACE_CSV if report == "cuda_gpu_trace" else API_TRACE_CSV
            Path(str(out_prefix) + f"_{report}.csv").write_text(csv_text)
        return mock.Mock(returncode=0, stdout=b"ok")

    monkeypatch.setattr("gprofiler.profilers.nsys.subprocess.run", fake_run)
    events = nsys_trace_to_timeline_events(nsys, rep, work, with_stacks=True)
    assert events is not None
    assert len(events["stacks"]) == 2
    # CorrID 101/102 (kernels + their launches) carry the shared stack; 103 the other
    launches = {e["corr"]: e for e in events["api"]}
    kernels = {e["corr"]: e for e in events["gpu"]}
    assert launches[101]["stack"] == launches[102]["stack"] == kernels[101]["stack"]
    assert launches[103]["stack"] != launches[101]["stack"]
    assert events["stacks"][launches[101]["stack"]][0].startswith("cudaLaunchKernel")


def test_generate_timeline_html_with_stacks():
    events = {
        "gpu": _parse_trace_csv(GPU_TRACE_CSV, "gpu"),
        "api": _parse_trace_csv(API_TRACE_CSV, "api"),
        "stacks": [["cudaLaunchKernel (libcudart.so)", "main (python3)"]],
    }
    for ev in events["api"] + events["gpu"]:
        ev["stack"] = 0 if ev["corr"] in (101, 102) else -1
    html = generate_nsys_timeline_html(events)
    assert html is not None
    assert '"stacks":[[' in html
    assert "cudaLaunchKernel (libcudart.so)" in html
    assert "showStack" in html
    # events pack 6 fields: start, dur, lane, corr, nameIdx, stackIdx
    assert ",0]" in html and ",-1]" in html


def test_generate_timeline_html_with_stacks_has_flamegraph():
    events = {
        "gpu": _parse_trace_csv(GPU_TRACE_CSV, "gpu"),
        "api": _parse_trace_csv(API_TRACE_CSV, "api"),
        "stacks": [["cudaLaunchKernel (libcudart.so)", "main (python3)"]],
    }
    for ev in events["api"] + events["gpu"]:
        ev["stack"] = 0 if ev["corr"] in (101, 102) else -1
    html = generate_nsys_timeline_html(events)
    assert html is not None
    assert "Launch-stack flamegraph" in html
    assert "fgDraw" in html


def test_generate_timeline_html_without_stacks_still_renders():
    events = {
        "gpu": _parse_trace_csv(GPU_TRACE_CSV, "gpu"),
        "api": _parse_trace_csv(API_TRACE_CSV, "api"),
    }
    html = generate_nsys_timeline_html(events)
    assert html is not None
    assert '"stacks":[]' in html


def test_generate_timeline_html_has_minimap_and_keys():
    events = {
        "gpu": _parse_trace_csv(GPU_TRACE_CSV, "gpu"),
        "api": _parse_trace_csv(API_TRACE_CSV, "api"),
    }
    html = generate_nsys_timeline_html(events)
    assert html is not None
    assert 'id="mini"' in html
    assert "drawMini" in html
    assert "keydown" in html


def test_nsys_trace_to_timeline_events_none_when_empty(tmp_path: Path, monkeypatch):
    nsys = tmp_path / "nsys"
    nsys.write_text("#!/bin/sh\n")
    nsys.chmod(0o755)
    rep = tmp_path / "cap.nsys-rep"
    rep.write_bytes(b"fake")

    def fake_run(cmd, **kwargs):
        return mock.Mock(returncode=1, stdout=b"no data")

    monkeypatch.setattr("gprofiler.profilers.nsys.subprocess.run", fake_run)
    assert nsys_trace_to_timeline_events(nsys, rep, tmp_path / "work") is None


_GPU_METRICS_HELP_AVAILABLE = b"""Possible --gpu-metrics-devices values are:
    0: Ada AD102 | NVIDIA L40S PCI[0000:34:00.0]
    all: Select all supported GPUs
    none: Disable GPU Metrics [Default]
"""

_GPU_METRICS_HELP_BUSY = b"""GPU Metrics: None of the installed GPUs are supported:
	Ada AD102 | NVIDIA L40S PCI[0000:34:00.0] - Already under profiling
See the user guide: https://docs.nvidia.com/nsight-systems/UserGuide/index.html#gpu-metrics
"""


def _install_session_nsys(tmp_path: Path, monkeypatch, seen: list, metrics_help: bytes = _GPU_METRICS_HELP_AVAILABLE):
    nsys = tmp_path / "nsys"
    nsys.write_text("#!/bin/sh\n")
    nsys.chmod(0o755)

    def fake_run(cmd, **kwargs):
        seen.append(list(cmd))
        if cmd[1] == "profile" and "--gpu-metrics-devices=help" in cmd:
            return mock.Mock(returncode=0, stdout=metrics_help)
        if cmd[1] == "status":
            return mock.Mock(returncode=0, stdout=b"collecting data\n")
        if cmd[1] == "start":
            Path(str(cmd[cmd.index("-o") + 1]) + ".nsys-rep").write_bytes(b"fake")
        elif cmd[1] == "export":
            import sqlite3

            out = Path(cmd[cmd.index("--output") + 1])
            out.parent.mkdir(parents=True, exist_ok=True)
            con = sqlite3.connect(out)
            con.executescript(
                """
                CREATE TABLE StringIds (id INTEGER PRIMARY KEY, value TEXT);
                CREATE TABLE CUPTI_ACTIVITY_KIND_KERNEL (
                    start INTEGER, end INTEGER, demangledName INTEGER
                );
                INSERT INTO StringIds VALUES (1, 'burn(float *, int, int)');
                INSERT INTO CUPTI_ACTIVITY_KIND_KERNEL VALUES (0, 28918591, 1);
                """
            )
            con.commit()
            con.close()
        elif cmd[1] == "stats":
            out_prefix = Path(cmd[cmd.index("-o") + 1])
            out_prefix.parent.mkdir(parents=True, exist_ok=True)
            (out_prefix.parent / (out_prefix.name + "_cuda_gpu_kern_sum.csv")).write_text(KERN_CSV)
        elif cmd[1] == "sessions":
            return mock.Mock(
                returncode=0,
                stdout=b"ID TIME STATE LAUNCH NAME\n1 07:51 Collection 1 gprofiler-cuda-burn\n",
            )
        return mock.Mock(returncode=0, stdout=b"ok")

    monkeypatch.setattr("gprofiler.profilers.nsys.subprocess.run", fake_run)
    monkeypatch.setattr("gprofiler.profilers.nsys.find_nsys", lambda explicit_path=None: nsys)
    return nsys


def test_collect_adhoc_html_on_rep_callback(tmp_path: Path, monkeypatch):
    reset_nsys_launch_session()
    seen = []
    _install_session_nsys(tmp_path, monkeypatch, seen)

    import threading

    stop = threading.Event()
    stop.set()
    seen_reps = []
    html = collect_nsys_adhoc_html(
        duration_sec=30,
        workload="/tmp/cuda_burn 30",
        work_dir=str(tmp_path / "work"),
        stop_event=stop,
        generate_html_fn=lambda collapsed: "<html>ok</html>",
        on_rep=seen_reps.append,
    )
    assert html == "<html>ok</html>"
    assert len(seen_reps) == 1
    assert seen_reps[0].name.endswith(".nsys-rep") and seen_reps[0].is_file()
    assert not any(cmd[1] == "launch" for cmd in seen)

    # a failing callback must not break HTML generation
    def boom(rep: Path) -> None:
        raise RuntimeError("boom")

    html = collect_nsys_adhoc_html(
        duration_sec=30,
        work_dir=str(tmp_path / "work2"),
        stop_event=stop,
        generate_html_fn=lambda collapsed: "<html>ok</html>",
        on_rep=boom,
    )
    assert html == "<html>ok</html>"
    reset_nsys_launch_session()


def test_start_attaches_to_the_client_session_and_stop_uses_the_same_name(tmp_path: Path, monkeypatch):
    reset_nsys_launch_session()
    seen = []
    nsys = _install_session_nsys(tmp_path, monkeypatch, seen)

    import threading

    stop = threading.Event()
    stop.set()
    html = collect_nsys_adhoc_html(
        duration_sec=30,
        workload="/tmp/cuda_deep 3600",
        work_dir=str(tmp_path / "work"),
        stop_event=stop,
        generate_html_fn=lambda collapsed: "<html>gpu</html>",
        capture_mode="launch",
    )
    assert html == "<html>gpu</html>"
    assert not any(cmd[1] == "launch" for cmd in seen)
    start = next(cmd for cmd in seen if cmd[1] == "start")
    assert "--session=gprofiler-cuda-burn" in start
    assert "-s" in start and start[start.index("-s") + 1] == "none"
    assert "--gpu-metrics-devices=all" in start
    assert "--gpu-metrics-frequency=11" in start
    status = next(cmd for cmd in seen if cmd[1] == "status")
    assert status == [str(nsys), "status", "--session=gprofiler-cuda-burn"]
    stop_cmd = next(cmd for cmd in seen if cmd[1] == "stop")
    assert stop_cmd == [str(nsys), "stop", "--session=gprofiler-cuda-burn"]

    prefixes = [cmd[cmd.index("-o") + 1] for cmd in seen if cmd[1] == "start"]
    html2 = collect_nsys_adhoc_html(
        duration_sec=30,
        work_dir=str(tmp_path / "work"),
        stop_event=stop,
        generate_html_fn=lambda collapsed: "<html>gpu</html>",
        capture_mode="launch",
    )
    assert html2 == "<html>gpu</html>"
    prefixes2 = [cmd[cmd.index("-o") + 1] for cmd in seen if cmd[1] == "start"]
    assert prefixes2[-1] != prefixes[0]
    reset_nsys_launch_session()


def test_collection_waits_out_the_configured_duration(tmp_path: Path, monkeypatch):
    reset_nsys_launch_session()
    seen = []
    _install_session_nsys(tmp_path, monkeypatch, seen)
    clock = {"t": 0.0}
    monkeypatch.setattr("gprofiler.profilers.nsys.time.monotonic", lambda: clock["t"])

    def fake_sleep(seconds):
        clock["t"] += seconds

    monkeypatch.setattr("gprofiler.profilers.nsys.time.sleep", fake_sleep)

    html = collect_nsys_adhoc_html(
        duration_sec=30,
        work_dir=str(tmp_path / "work"),
        generate_html_fn=lambda collapsed: "<html>gpu</html>",
    )
    assert html == "<html>gpu</html>"
    assert clock["t"] >= 30
    assert not any(cmd[1] == "launch" for cmd in seen)
    reset_nsys_launch_session()


def test_missing_session_lists_sessions_and_does_not_launch(tmp_path: Path, monkeypatch):
    reset_nsys_launch_session()
    seen = []
    nsys = tmp_path / "nsys"
    nsys.write_text("#!/bin/sh\n")
    nsys.chmod(0o755)

    def fake_run(cmd, **kwargs):
        seen.append(list(cmd))
        if cmd[1] == "sessions":
            return mock.Mock(returncode=0, stdout=b"ID TIME STATE LAUNCH NAME\n")
        return mock.Mock(returncode=1, stdout=b"no session named gprofiler-cuda-burn")

    monkeypatch.setattr("gprofiler.profilers.nsys.subprocess.run", fake_run)
    monkeypatch.setattr("gprofiler.profilers.nsys.find_nsys", lambda explicit_path=None: nsys)

    html = collect_nsys_adhoc_html(
        duration_sec=30,
        work_dir=str(tmp_path / "work"),
        generate_html_fn=lambda collapsed: "<html>gpu</html>",
    )
    assert html is None
    assert not any(cmd[1] == "launch" for cmd in seen)
    assert any(cmd[1:] == ["sessions", "list"] for cmd in seen)
    assert not any(cmd[1] == "stop" for cmd in seen)
    reset_nsys_launch_session()


def test_second_start_while_collecting_is_refused(tmp_path: Path, monkeypatch):
    reset_nsys_launch_session()
    from gprofiler.profilers.nsys import _nsys_launch_session

    seen = []
    nsys = _install_session_nsys(tmp_path, monkeypatch, seen)
    assert _nsys_launch_session.start_collection(nsys, tmp_path / "one" / "cap")
    assert _nsys_launch_session.start_collection(nsys, tmp_path / "two" / "cap") is False
    stopped = _nsys_launch_session.stop_collection(nsys)
    assert stopped is not None and stopped.name.endswith(".nsys-rep")
    assert _nsys_launch_session.stop_collection(nsys) is None
    reset_nsys_launch_session()


def test_idle_status_text_is_not_collecting():
    from gprofiler.profilers.nsys import _status_is_collecting

    assert _status_is_collecting("collecting data")
    assert not _status_is_collecting("start executed. use the 'launch' command to start the collection")


def test_host_nsys_argv_unchanged_when_mount_namespace_matches(monkeypatch):
    monkeypatch.setattr("gprofiler.profilers.nsys._in_separate_mount_namespace", lambda: False)
    monkeypatch.setattr("gprofiler.profilers.nsys._nsys_launch_target", lambda: None)
    assert host_nsys_argv(["/usr/bin/nsys", "sessions", "list"]) == ["/usr/bin/nsys", "sessions", "list"]


def test_host_nsys_argv_enters_host_mount_namespace_as_session_owner(monkeypatch):
    monkeypatch.setattr("gprofiler.profilers.nsys._in_separate_mount_namespace", lambda: True)
    monkeypatch.setattr("gprofiler.profilers.nsys._nsys_launch_target", lambda: None)
    monkeypatch.setattr("gprofiler.profilers.nsys._host_session_owner", lambda: (24394, 100))
    monkeypatch.setattr("gprofiler.profilers.nsys.shutil.which", lambda name: f"/usr/bin/{name}")
    argv = host_nsys_argv(["/opt/nvidia/nsys", "start", "--session=gprofiler-cuda-burn"])
    assert argv == [
        "nsenter",
        "--mount=/proc/1/ns/mnt",
        "--",
        "setpriv",
        "--reuid=24394",
        "--regid=100",
        "--clear-groups",
        "--inh-caps",
        "+sys_admin",
        "--ambient-caps",
        "+sys_admin",
        "--",
        "/opt/nvidia/nsys",
        "start",
        "--session=gprofiler-cuda-burn",
    ]


def test_exec_nsys_drops_agent_temp_dir_vars(monkeypatch):
    # nsys finds sessions under its temp dir; the agent's values would hide the client's session.
    from gprofiler.profilers.nsys import _exec_nsys

    monkeypatch.setenv("TMPDIR", "/tmp/gprofiler_tmp")
    monkeypatch.setenv("TEMP", '{"ip": "10.1.33.0", "port": 9192}')
    monkeypatch.setenv("TMP", "/tmp/gprofiler_tmp")
    monkeypatch.setenv("TEMPDIR", "/tmp/gprofiler_tmp")
    monkeypatch.setattr("gprofiler.profilers.nsys._in_separate_mount_namespace", lambda: False)
    monkeypatch.setattr("gprofiler.profilers.nsys._nsys_launch_target", lambda: None)
    with mock.patch("gprofiler.profilers.nsys.subprocess.run") as run:
        _exec_nsys(["/usr/bin/nsys", "sessions", "list"], timeout=5)
    env = run.call_args.kwargs["env"]
    assert not {"TMPDIR", "TMP", "TEMP", "TEMPDIR"} & env.keys()
    assert env["PATH"] == os.environ["PATH"]


def _launch_target(**overrides) -> _NsysLaunchTarget:
    fields = dict(
        pid=4242,
        exe="/nsys/nsys",
        uid=0,
        gid=0,
        tmpdir="/nsys/tmp",
        foreign_mount=True,
        foreign_pid=True,
        foreign_ipc=True,
        foreign_net=True,
    )
    fields.update(overrides)
    return _NsysLaunchTarget(**fields)


def test_is_nsys_launch_argv_matches_launch_only():
    from gprofiler.profilers.nsys import _is_nsys_launch_argv

    assert _is_nsys_launch_argv(["/nsys/pkg/opt/nvidia/nsight-systems/2026.3.2/bin/nsys", "launch", "--session-new=p2p"])
    assert not _is_nsys_launch_argv(["/usr/bin/nsys", "profile", "-t", "cuda"])
    assert not _is_nsys_launch_argv(["/bin/bash", "-c", "nsys launch"])
    assert not _is_nsys_launch_argv(["nsys"])


def test_host_nsys_argv_enters_launch_namespace(monkeypatch):
    monkeypatch.setattr("gprofiler.profilers.nsys._nsys_launch_target", lambda: _launch_target())
    monkeypatch.setattr("gprofiler.profilers.nsys.shutil.which", lambda name: f"/usr/bin/{name}")
    argv = host_nsys_argv(["/opt/nvidia/nsys", "sessions", "list"])
    assert argv == [
        "nsenter",
        "--target=4242",
        "--mount",
        "--ipc",
        "--net",
        "--pid",
        "--wd",
        "--",
        "/nsys/nsys",
        "sessions",
        "list",
    ]


def test_host_nsys_argv_enters_ipc_namespace_alone(monkeypatch):
    monkeypatch.setattr(
        "gprofiler.profilers.nsys._nsys_launch_target",
        lambda: _launch_target(foreign_mount=False, foreign_pid=False, foreign_ipc=True, foreign_net=False),
    )
    monkeypatch.setattr("gprofiler.profilers.nsys.shutil.which", lambda name: f"/usr/bin/{name}")
    argv = host_nsys_argv(["/opt/nvidia/nsys", "start", "--session=p2p"])
    assert argv == [
        "nsenter",
        "--target=4242",
        "--ipc",
        "--wd",
        "--",
        "/nsys/nsys",
        "start",
        "--session=p2p",
    ]


def test_host_nsys_argv_setpriv_inside_launch_namespace(monkeypatch):
    monkeypatch.setattr(
        "gprofiler.profilers.nsys._nsys_launch_target",
        lambda: _launch_target(uid=1000, gid=1000),
    )
    monkeypatch.setattr("gprofiler.profilers.nsys.shutil.which", lambda name: f"/usr/bin/{name}")
    argv = host_nsys_argv(["/opt/nvidia/nsys", "start", "--session=p2p"])
    assert argv[:8] == ["nsenter", "--target=4242", "--mount", "--ipc", "--net", "--pid", "--wd", "--"]
    assert argv[8:] == [
        "setpriv",
        "--reuid=1000",
        "--regid=1000",
        "--clear-groups",
        "--inh-caps",
        "+sys_admin",
        "--ambient-caps",
        "+sys_admin",
        "--",
        "/nsys/nsys",
        "start",
        "--session=p2p",
    ]


def test_exec_nsys_passes_launch_tmpdir(monkeypatch):
    from gprofiler.profilers.nsys import _exec_nsys

    monkeypatch.setenv("TMPDIR", "/tmp/gprofiler_tmp")
    monkeypatch.setenv("TEMP", '{"ip": "10.1.33.0", "port": 9192}')
    monkeypatch.setattr(
        "gprofiler.profilers.nsys._nsys_launch_target",
        lambda: _launch_target(foreign_mount=False, foreign_pid=False, foreign_ipc=False, foreign_net=False),
    )
    with mock.patch("gprofiler.profilers.nsys.subprocess.run") as run:
        _exec_nsys(["/usr/bin/nsys", "sessions", "list"], timeout=5)
    env = run.call_args.kwargs["env"]
    assert env["TMPDIR"] == "/nsys/tmp"
    assert "TEMP" not in env
    assert run.call_args.args[0][0] == "/nsys/nsys"


def test_find_nsys_prefers_explicit_over_launch_process(monkeypatch, tmp_path: Path):
    fake = tmp_path / "nsys"
    fake.write_text("#!/bin/sh\n")
    fake.chmod(0o755)
    monkeypatch.delenv("NSYS_PATH", raising=False)
    monkeypatch.setattr("gprofiler.profilers.nsys._nsys_launch_target", lambda: _launch_target())
    found = find_nsys(str(fake))
    assert found == fake.resolve()


def test_find_nsys_uses_launch_exe_when_host_binary_missing(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.delenv("NSYS_PATH", raising=False)
    monkeypatch.setattr("gprofiler.profilers.nsys._nsys_launch_target", lambda: _launch_target())
    assert find_nsys(None) == Path("/nsys/nsys")


def test_pull_launch_outputs_copies_report(tmp_path: Path, monkeypatch):
    local_dir = tmp_path / "agent" / "launch_1"
    root = tmp_path / "root"
    remote = Path(str(root) + str(local_dir))
    remote.mkdir(parents=True)
    (remote / "gprofiler_nsys_capture.nsys-rep").write_bytes(b"rep")
    monkeypatch.setattr("gprofiler.profilers.nsys._launch_fs_root", lambda: root)
    _pull_launch_outputs(local_dir)
    assert (local_dir / "gprofiler_nsys_capture.nsys-rep").read_bytes() == b"rep"


def test_parse_nsys_sessions_list_table_and_name_blocks():
    table = "ID TIME STATE LAUNCH NAME\n1 07:51 Collection 1 gprofiler-cuda-burn\n2 08:01 Idle 1 other session\n"
    assert parse_nsys_sessions_list(table) == [
        {"name": "gprofiler-cuda-burn", "state": "Collection"},
        {"name": "other session", "state": "Idle"},
    ]
    blocks = "Session ID: 1\nName: cuda-burn\nState: Collecting data\nName: second\nState: Idle\n"
    assert parse_nsys_sessions_list(blocks) == [
        {"name": "cuda-burn", "state": "Collecting"},
        {"name": "second", "state": "Idle"},
    ]
    assert parse_nsys_sessions_list("") == []
    # nsys 2025.1.3 on the host: fixed-width header, single-token STATE.
    real = (
        "              ID         TIME                       STATE LAUNCH NAME\n"
        "       101971767        00:00                    Launched      1 gprofiler-dropdown-probe\n"
    )
    assert parse_nsys_sessions_list(real) == [{"name": "gprofiler-dropdown-probe", "state": "Launched"}]
    assert parse_nsys_sessions_list(real.splitlines()[0]) == []


def test_resolve_nsys_session_name_rejects_unsafe_values():
    assert resolve_nsys_session_name(None) == "gprofiler-cuda-burn"
    assert resolve_nsys_session_name("  cuda-burn  ") == "cuda-burn"
    assert resolve_nsys_session_name("--session") == "gprofiler-cuda-burn"
    assert resolve_nsys_session_name("bad\nname") == "gprofiler-cuda-burn"


def test_list_nsys_sessions_parses_and_caches(monkeypatch):
    reset_nsys_sessions_cache()
    calls = []

    def fake_exec(cmd, timeout):
        calls.append(list(cmd))
        text = "ID TIME STATE LAUNCH NAME\n1 07:51 Collection 1 gprofiler-cuda-burn\n"
        return mock.Mock(returncode=0, stdout=text.encode())

    monkeypatch.setattr("gprofiler.profilers.nsys.find_nsys", lambda explicit_path=None: Path("/usr/bin/nsys"))
    monkeypatch.setattr("gprofiler.profilers.nsys._exec_nsys", fake_exec)
    expected = [{"name": "gprofiler-cuda-burn", "state": "Collection"}]
    assert list_nsys_sessions() == expected
    assert list_nsys_sessions() == expected
    assert calls == [["/usr/bin/nsys", "sessions", "list"]]
    reset_nsys_sessions_cache()


def test_list_nsys_sessions_clears_report_when_nsys_is_missing(monkeypatch):
    reset_nsys_sessions_cache()
    monkeypatch.setattr("gprofiler.profilers.nsys.find_nsys", lambda explicit_path=None: None)
    assert list_nsys_sessions() == []
    reset_nsys_sessions_cache()


def test_list_nsys_sessions_clears_report_when_list_fails(monkeypatch):
    reset_nsys_sessions_cache()
    monkeypatch.setattr("gprofiler.profilers.nsys.find_nsys", lambda explicit_path=None: Path("/usr/bin/nsys"))
    monkeypatch.setattr(
        "gprofiler.profilers.nsys._exec_nsys",
        lambda cmd, timeout: mock.Mock(returncode=1, stdout=b"nsys: command failed"),
    )
    assert list_nsys_sessions() == []
    reset_nsys_sessions_cache()


def test_gpu_metrics_help_requires_a_listed_device():
    available = """Possible --gpu-metrics-devices values are:
    1: Turing TU104 | GeForce RTX 2070 SUPER PCI[0000:65:00.0]
    all: Select all supported GPUs
    cuda-visible: Select GPUs that match CUDA_VISIBLE_DEVICES
    none: Disable GPU Metrics [Default]
Some GPUs are not supported:
    0: Volta GV100 | Quadro GV100 PCI[0000:17:00.0]
"""
    busy = """GPU Metrics: None of the installed GPUs are supported:
	Ada AD102 | NVIDIA L40S PCI[0000:34:00.0] - Already under profiling
"""
    denied = """GPU Metrics: None of the installed GPUs are supported:
	Ampere GA102 | NVIDIA A10G PCI[0000:00:1e.0] - Insufficient privilege
"""
    assert gpu_metrics_counters_available(available)
    assert not gpu_metrics_counters_available(busy)
    assert not gpu_metrics_counters_available(denied)
    assert not gpu_metrics_counters_available("ok")


def test_start_omits_gpu_metrics_when_counters_are_busy(tmp_path: Path, monkeypatch):
    reset_nsys_launch_session()
    seen = []
    _install_session_nsys(tmp_path, monkeypatch, seen, metrics_help=_GPU_METRICS_HELP_BUSY)

    import threading

    stop = threading.Event()
    stop.set()
    html = collect_nsys_adhoc_html(
        duration_sec=30,
        work_dir=str(tmp_path / "work"),
        stop_event=stop,
        generate_html_fn=lambda collapsed: "<html>gpu</html>",
        capture_mode="launch",
        frequency=11,
    )
    assert html == "<html>gpu</html>"
    help_cmd = next(cmd for cmd in seen if "--gpu-metrics-devices=help" in cmd)
    start = next(cmd for cmd in seen if cmd[1] == "start")
    assert seen.index(help_cmd) < seen.index(start)
    assert "--session=gprofiler-cuda-burn" in start
    assert "-s" in start and start[start.index("-s") + 1] == "none"
    assert not any(arg.startswith("--gpu-metrics-") for arg in start)
    reset_nsys_launch_session()


def test_gpu_metrics_use_console_frequency_and_process_cap():
    assert nsys_gpu_metrics_frequency(11) == 11
    assert nsys_gpu_metrics_frequency(1) == 10
    assert nsys_gpu_metrics_frequency(500_000) == 200_000
    assert nsys_gpu_metrics_args(49, 10) == [
        "--gpu-metrics-devices=all",
        "--gpu-metrics-frequency=49",
    ]
    assert nsys_gpu_metrics_args(11, 0) == [
        "--gpu-metrics-devices=all",
        "--gpu-metrics-frequency=11",
    ]


def test_start_uses_the_requested_session_name(tmp_path: Path, monkeypatch):
    reset_nsys_launch_session()
    seen = []
    _install_session_nsys(tmp_path, monkeypatch, seen)

    import threading

    stop = threading.Event()
    stop.set()
    html = collect_nsys_adhoc_html(
        duration_sec=30,
        work_dir=str(tmp_path / "work"),
        stop_event=stop,
        generate_html_fn=lambda collapsed: "<html>gpu</html>",
        session_name="other-session",
        frequency=49,
        max_processes=0,
    )
    assert html == "<html>gpu</html>"
    start = next(cmd for cmd in seen if "start" in cmd)
    assert "--session=other-session" in start
    assert "--gpu-metrics-devices=all" in start
    assert "--gpu-metrics-frequency=49" in start
    stop_cmds = [cmd for cmd in seen if "stop" in cmd]
    assert stop_cmds
    assert all("--session=other-session" in cmd for cmd in stop_cmds)
    reset_nsys_launch_session()
