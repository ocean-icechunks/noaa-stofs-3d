#!/usr/bin/env python
"""Compare values read through a store with the same values read straight from NOAA's files with h5py.

    python scripts/check_store.py /tmp/stofs/stofs3d-atl-best --hours 2
    python scripts/check_store.py https://data.source.coop/ocean-icechunks/noaa-stofs-3d/stofs3d-atl-best

Each hour compares every variable over a block of its mesh (whole-mesh chunks of 3-D variables are about 150 MB, so
only --names3d are read).
"""
import argparse

import h5py
import icechunk
import numpy as np
import xarray as xr

import build_stofs3d as b
import metadata as md


def open_store(where):
    storage = icechunk.http_storage(where) if where.startswith("http") else icechunk.local_filesystem_storage(where)
    repo = icechunk.Repository.open(storage, authorize_virtual_chunk_access=icechunk.containers_credentials(
        {b.SRC: icechunk.s3_anonymous_credentials()}))
    return xr.open_zarr(repo.readonly_session("main").store, consolidated=False, chunks=None, decode_timedelta=True,
                        mask_and_scale=False)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("store")
    ap.add_argument("--hours", type=int, default=2, help="how many random hours to compare")
    ap.add_argument("--names3d", nargs="*", default=["horizontalVelX"])
    ap.add_argument("--static", action="store_true", help="also compare the mesh arrays in full (about 500 MB)")
    ap.add_argument("--seed", type=int, default=0)
    args = ap.parse_args()
    ds, rng, n = open_store(args.store), np.random.default_rng(args.seed), 0
    s3 = b.source()

    def source_file(run, kind, part):
        return h5py.File(b.RemoteFile(s3, b.key(run, kind, part)), "r")

    def same(name, got, want):
        nonlocal n
        if not np.array_equal(got, want):
            raise SystemExit(f"{name}: values differ from the source")
        n += got.size

    for _ in range(args.hours):
        if "step" in ds.dims:
            at = dict(time=int(rng.integers(ds.sizes["time"])), step=int(rng.integers(ds.sizes["step"])))
            run, i = b.run_name(ds.time.values[at["time"]]), at["step"]
        else:
            at = dict(time=int(rng.integers(ds.sizes["time"])))
            run = b.run_name(ds.reference_time.values[at["time"]])
            i = int(np.searchsorted(b.LEADS, ds.step.values[at["time"]] / np.timedelta64(1, "h")))
        one = ds.isel(at)
        for kind, names in md.SOURCES.items():
            if kind.startswith("fields.") and kind != "fields.out2d" and kind[7:] not in args.names3d:
                continue
            with source_file(run, kind, b.PARTS[i // b.FILE_H]) as f:
                units = f["time"].attrs["units"]
                units = (units.decode() if isinstance(units, bytes) else units)[14:33]
                valid = np.datetime64(units.replace(" ", "T")) + np.timedelta64(int(f["time"][i % b.FILE_H]), "s")
                stored = one.time.values + (one.step.values if "step" in ds.dims else np.timedelta64(0, "h"))
                if valid != stored:
                    raise SystemExit(f"{at}: stored time {stored}, source {valid}")
                for name in names:
                    v = one[md.store_name(name)]
                    # a block across a chunk boundary of the source, and the end of the mesh
                    m = v.shape[0]
                    c = f[name].chunks[1] if f[name].chunks[1] < m else m // 2
                    for sel in (slice(c - 3000, c + 3000), slice(m - 3000, m)):
                        same(name, v.isel({v.dims[0]: sel}).values, f[name][i % b.FILE_H][sel])
        print(f"{run} lead {b.LEADS[i]:+d} h: equal", flush=True)
    if args.static:
        run = b.run_name((ds.time if "step" in ds.dims else ds.reference_time).values[-1])
        for name, (kind, src, _, _) in md.STATIC.items():
            with source_file(run, kind, b.PARTS[-1]) as f:
                same(name, ds[name].values, f[src or name][:])
        print(f"mesh: equal to the last file of run {run}")
    print(f"{n} values equal")


if __name__ == "__main__":
    main()
