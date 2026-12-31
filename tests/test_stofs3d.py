"""Offline tests: the choice of runs, and the CF and UGRID metadata. `pytest tests`"""
import re
import sys
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).parents[1] / "scripts"))
import build_stofs3d as b  # noqa: E402
import metadata as md  # noqa: E402

DIMS = {"field2d": [md.NODE], "fields.out2d": [md.NODE]}


def all_attributes():
    for kind, names in md.SOURCES.items():
        for n in names:
            dims = {"dryFlagElement": [md.FACE], "dryFlagSide": [md.EDGE]}.get(n, DIMS.get(kind, [md.NODE, md.LAYER]))
            yield md.store_name(n), md.attributes(kind, n, dims, np.dtype("f4"))
    for n in md.STATIC:
        yield n, md.static_attributes(n)


NAMES = {n for n, _ in all_attributes()} | set(md.TOPOLOGY) | set(md.DEPTHS) | {"crs"}


def test_best_uses_newest_run_and_nowcast_for_the_past():
    s = b.best_series(["20260817", "20260818", "20260819"])
    t = pd.DatetimeIndex([x[0] for x in s])
    assert (np.diff(t) == np.timedelta64(1, "h")).all()
    assert t[0] == pd.Timestamp("2026-08-16 13:00") and t[-1] == pd.Timestamp("2026-08-23 12:00")
    for when, run, i in s:
        assert b.reference_time(run) + pd.Timedelta(hours=int(b.LEADS[i])) == when
        assert run == "20260819" or b.LEADS[i] <= 0


def test_best_fills_a_missing_run_with_the_previous_forecast():
    s = {t: (r, b.LEADS[i]) for t, r, i in b.best_series(["20260817", "20260819"])}
    assert s[pd.Timestamp("2026-08-18 12:00")] == ("20260817", 24)
    assert s[pd.Timestamp("2026-08-18 13:00")] == ("20260819", -23)


def test_updates_start_after_the_stored_runs():
    runs = [f"2026090{i}" for i in range(1, 8)]
    assert b.batch_ends(runs, None, 3) == [3, 6, 7]
    assert b.batch_ends(runs, "20260906", 3) == [7]
    assert b.batch_ends(runs, "20260907", 3) == [7]
    assert b.batch_ends(runs, "20260902", 3) == [5, 7]


def test_parts_cover_the_leads():
    assert len(b.PARTS) * b.FILE_H == len(b.LEADS) == 120
    assert b.PARTS[0] == "n001_012" and b.PARTS[2] == "f001_012" and b.PARTS[-1] == "f085_096"
    assert b.LEADS[2 * b.FILE_H] == 1


def test_names_and_references_between_variables():
    for name, a in all_attributes():
        assert re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", name)
        for k in ("coordinates", "ancillary_variables", "mesh", "grid_mapping"):
            assert set(a.get(k, "").split()) <= NAMES, (name, k)
    for a in md.TOPOLOGY.values():
        for k, v in a.items():
            if k.endswith(("_coordinates", "_connectivity")):
                assert set(v.split()) <= NAMES


def test_field2d_uses_the_triangles():
    a = md.attributes("field2d", "zeta", [md.NODE], np.dtype("f8"))
    assert a["mesh"] == md.TRIMESH and a["location"] == "node"
    assert md.STATIC[md.TOPOLOGY[md.TRIMESH]["face_node_connectivity"]][2][1] == "nvertex"
