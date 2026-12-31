#!/usr/bin/env python
"""Build or update virtual Icechunk stores for NOAA's STOFS-3D-Atlantic forecasts (SCHISM).

Source: s3://noaa-nos-stofs3d-pds/STOFS-3D-Atl/stofs_3d_atl.<run>/, NetCDF4, one run a day at 12:00 UTC. A run is
hourly, a 24 h nowcast then a 96 h forecast, in ten 12-hour files for each of nine file types:

    stofs_3d_atl.t12z.field2d_<hours>.nc           surface, bottom, 0.5 m and 4.5 m fields, uncompressed
    stofs_3d_atl.t12z.fields.out2d_<hours>.nc      native SCHISM 2-D output and the mesh
    stofs_3d_atl.t12z.fields.<name>_<hours>.nc     native SCHISM 3-D output, one variable per file

Two stores, each holding all the variables on one mesh with CF and UGRID metadata (metadata.py):

    stofs3d-atl-fmrc   (time, step, ...)  time = cycle time (12:00 UTC on the run date), step = lead, -23..96 h.
                                          Steps up to 0 are the nowcast.
    stofs3d-atl-best   (time, ...)        time = valid time, each hour from the newest run that has it, so the past
                                          is all nowcast. `reference_time` and `step` record the choice.

NOAA changed the mesh and added variables with the run of 2026-08-17, so the stores start there. Every file is
checked against the layout, and every run against the mesh, of the runs already stored; a change stops the update.

    python scripts/build_stofs3d.py --local /tmp/stofs --max-runs 2   # small test in a local folder
    python scripts/build_stofs3d.py --create                          # first build on Source Cooperative
    python scripts/build_stofs3d.py --expire-days 7                   # what the daily workflow runs
"""
import argparse
import datetime
import hashlib
import io
import json
import multiprocessing
import os
import re
import sys
import time
from concurrent.futures import ProcessPoolExecutor

import h5py
import icechunk
import numpy as np
import pandas as pd
import xarray as xr
import zarr
from obstore.store import S3Store
from xarray.backends.zarr import FillValueCoder
from zarr.codecs import BytesCodec
from zarr.codecs.numcodecs import Shuffle, Zlib

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import metadata as md  # noqa: E402

BUCKET = "noaa-nos-stofs3d-pds"
SRC = f"s3://{BUCKET}/"
FIRST_RUN = "20260817"
CYCLE_H, FILE_H, LEADS = 12, 12, np.arange(-23, 97)
PARTS = [f"n{i:03d}_{i + 11:03d}" for i in (1, 13)] + [f"f{i:03d}_{i + 11:03d}" for i in range(1, 97, 12)]
KINDS = list(md.SOURCES)
SPLIT = {"field2d": 19}       # chunks to make of each uncompressed source chunk of 1,526,061 nodes
EPOCH = pd.Timestamp("2026-08-16")
MESH_SAMPLES = ["SCHISM_hgrid_node_x", "SCHISM_hgrid_node_y", "depth", "SCHISM_hgrid_face_nodes", "SCHISM_hgrid_edge_nodes"]


def log(msg):
    print(f"{time.strftime('%H:%M:%S')} {msg}", flush=True)


def source():
    return S3Store(BUCKET, region="us-east-1", skip_signature=True)


def key(run, kind, part):
    return f"STOFS-3D-Atl/stofs_3d_atl.{run}/stofs_3d_atl.t12z.{kind}_{part}.nc"


def list_runs():
    """(complete runs, incomplete runs) from FIRST_RUN on."""
    s3 = source()
    days = [re.search(r"stofs_3d_atl\.(\d{8})$", p.rstrip("/"))
            for p in s3.list_with_delimiter("STOFS-3D-Atl/")["common_prefixes"]]
    good, bad = [], []
    for run in sorted(m[1] for m in days if m and m[1] >= FIRST_RUN):
        have = {o["path"] for batch in s3.list(f"STOFS-3D-Atl/stofs_3d_atl.{run}/") for o in batch}
        (good if all(key(run, k, p) in have for k in KINDS for p in PARTS) else bad).append(run)
    return good, bad


# ---- reading the source files ------------------------------------------------------------------------------------

class RemoteFile(io.RawIOBase):
    """Read-only file on S3 that keeps the 256 KiB blocks it has fetched; h5py reads headers in many small pieces."""

    BLOCK = 2 ** 18

    def __init__(self, s3, path):
        self.s3, self.path, self.pos, self.blocks = s3, path, 0, {}
        self.size = s3.head(path)["size"]

    def readable(self):
        return True

    def seekable(self):
        return True

    def tell(self):
        return self.pos

    def seek(self, offset, whence=0):
        self.pos = offset + (0, self.pos, self.size)[whence]
        return self.pos

    def readinto(self, buf):
        start, end = self.pos, min(self.pos + len(buf), self.size)
        if end <= start:
            return 0
        i0, i1 = start // self.BLOCK, (end - 1) // self.BLOCK
        miss = [i for i in range(i0, i1 + 1) if i not in self.blocks]
        if miss:
            a, b = miss[0] * self.BLOCK, min((miss[-1] + 1) * self.BLOCK, self.size)
            data = bytes(self.s3.get_range(self.path, start=a, end=b))
            for i in range(miss[0], miss[-1] + 1):
                self.blocks[i] = data[i * self.BLOCK - a:(i + 1) * self.BLOCK - a]
        data = b"".join(self.blocks[i] for i in range(i0, i1 + 1))
        buf[:end - start] = data[start - i0 * self.BLOCK:end - i0 * self.BLOCK]
        self.pos = end
        return end - start


def var_layout(d):
    p = d.id.get_create_plist()
    filters = [[p.get_filter(i)[0], list(p.get_filter(i)[2])] for i in range(p.get_nfilters())]
    miss = d.attrs.get("missing_value", d.attrs.get("_FillValue", [d.fillvalue]))
    return dict(shape=list(d.shape), dtype=d.dtype.str, chunks=list(d.chunks or d.shape), filters=filters,
                fill=np.asarray(miss).ravel()[0].item())


def scan_file(item):
    """Layout and chunk byte ranges of one file, checked to hold the 12 hours that its name says."""
    run, kind, part = item
    path = key(run, kind, part)
    for attempt in range(4):
        try:
            with h5py.File(RemoteFile(source(), path), "r") as f:
                return _scan(f, run, kind, part, path)
        except OSError:
            if attempt == 3:
                raise
            time.sleep(2 ** attempt)


def _scan(f, run, kind, part, path):
    units = f["time"].attrs["units"]
    m = re.match(r"seconds since (\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)", units.decode() if isinstance(units, bytes) else units)
    valid = pd.Timestamp(m[1]) + pd.to_timedelta(f["time"][:].astype("f8"), "s")
    lead = ((valid - reference_time(run)) / pd.Timedelta(hours=1)).to_numpy()
    first = PARTS.index(part) * FILE_H
    if not np.array_equal(lead, LEADS[first:first + FILE_H]):
        raise ValueError(f"{path}: leads are {lead}, not {LEADS[first]}..{LEADS[first + FILE_H - 1]} h")
    layout, refs, static = {}, {}, {}
    for n in md.SOURCES[kind]:
        d = f[n]
        layout[n] = var_layout(d)
        grid = [-(-s // c) for s, c in zip(d.shape, d.chunks)]
        off, size = np.zeros(grid, "u8"), np.zeros(grid, "u8")
        for i in range(d.id.get_num_chunks()):
            c = d.id.get_chunk_info(i)
            if c.filter_mask:
                raise ValueError(f"{path}: {n} has a chunk that skips a filter")
            at = tuple(o // s for o, s in zip(c.chunk_offset, d.chunks))
            off[at], size[at] = c.byte_offset, c.size
        if not size.all():
            raise ValueError(f"{path}: {n} has missing chunks")
        refs[n] = off, size
    for n, (k, src, _, _) in md.STATIC.items():
        if k == kind:
            d = f[src or n]
            layout[n] = var_layout(d)
            if d.chunks or d.id.get_offset() is None:
                raise ValueError(f"{path}: {n} is not contiguous")
            static[n] = d.id.get_offset(), d.id.get_storage_size()
    mesh = None
    if kind == "fields.out2d" and part == PARTS[0]:
        h = hashlib.sha256()
        for n in MESH_SAMPLES:       # 5 blocks of 4096 rows from each array
            for i in np.linspace(0, len(f[n]) - 4096, 5).astype(int):
                h.update(f[n][i:i + 4096].tobytes())
        mesh = h.hexdigest()
    return dict(run=run, kind=kind, part=part, path=path, layout=layout, refs=refs, static=static, mesh=mesh)


def digest(layout):
    return hashlib.sha256(json.dumps(layout, sort_keys=True).encode()).hexdigest()


class Scanner:
    """Scans runs on demand and keeps the results while both stores use them."""

    def __init__(self, workers):
        self.cache = {}
        # processes, since h5py holds one lock per process
        self.pool = ProcessPoolExecutor(workers, mp_context=multiprocessing.get_context("spawn"))

    def __call__(self, runs):
        new = [r for r in runs if r not in self.cache]
        for info in self.pool.map(scan_file, [(r, k, p) for r in new for k in KINDS for p in PARTS]):
            self.cache.setdefault(info["run"], {})[info["kind"], info["part"]] = info
        if new:
            log(f"scanned {len(new)} runs, {len(new) * len(KINDS) * len(PARTS)} files")
        return {r: self.cache[r] for r in runs}

    def forget(self):
        self.cache.clear()


def signature(files):
    """(layout, mesh) of one run; all its files must agree."""
    out = {}
    for (kind, part), info in files.items():
        if digest(info["layout"]) != digest(files[kind, PARTS[0]]["layout"]):
            raise ValueError(f"{info['path']}: layout differs from the first file of the run")
        out[kind] = info["layout"]
    return digest(out), files["fields.out2d", PARTS[0]]["mesh"]


def check_signatures(scanned, expected=None):
    for run, files in scanned.items():
        sig = signature(files)
        expected = expected or sig
        if sig != tuple(expected):
            raise SystemExit(f"run {run}: {'file layout' if sig[0] != expected[0] else 'mesh'} differs from the runs "
                             "already stored. These runs need a store of their own.")
    return expected


# ---- times -------------------------------------------------------------------------------------------------------

def reference_time(run):
    return pd.Timestamp(run) + pd.Timedelta(hours=CYCLE_H)


def run_name(ref):
    return f"{pd.Timestamp(ref):%Y%m%d}"


def best_series(runs):
    """[(valid time, run, index into LEADS)]: every valid hour from the newest run that has it."""
    pick = {}
    for r in sorted(runs):
        for i, lead in enumerate(LEADS):
            pick[reference_time(r) + pd.Timedelta(hours=int(lead))] = (r, i)
    return [(t, *pick[t]) for t in sorted(pick)]


def batch_ends(runs, latest, size):
    """How many of `runs` to use for each commit, starting after the newest stored run `latest`."""
    have = 0 if latest is None else sum(r <= latest for r in runs)
    return [min(e, len(runs)) for e in range(have + size, len(runs) + size, size)] or [len(runs)]


def hours(ts):
    return ((pd.DatetimeIndex(ts) - EPOCH) / pd.Timedelta(hours=1)).to_numpy().astype("i8")


# ---- writing the stores ------------------------------------------------------------------------------------------

def split(kind):
    return SPLIT.get(kind, 1)


def create_arrays(store, lead_coords, files):
    """Coordinates, mesh and empty time-varying arrays, laid out like the source files."""
    ds = xr.Dataset(coords=lead_coords, attrs=md.GLOBAL)
    for n, z in md.DEPTHS.items():
        ds.coords[n] = ((), z, {"standard_name": "depth", "units": "m", "positive": "down",
                                "long_name": "depth below the free surface"})
    enc = {n: {"dtype": "int64", "chunks": (4096,), "units": "hours" if n == "step" else f"hours since {EPOCH:%Y-%m-%d}"}
           for n in lead_coords}
    ds.to_zarr(store, mode="w", encoding=enc, consolidated=False, zarr_format=3)
    root = zarr.open_group(store, mode="r+")
    for n, a in {**md.TOPOLOGY, "crs": md.CRS}.items():
        root.create_array(n, shape=(), dtype="int32", fill_value=0, attributes=a, dimension_names=())[()] = 0

    def add(name, lay, dims, shape, chunks, attrs):
        dt = np.dtype(lay["dtype"])
        fill = dt.type(lay["fill"])
        codecs = [Shuffle(elementsize=c[0]) if f == h5py.h5z.FILTER_SHUFFLE else Zlib(level=c[0])
                  for f, c in lay["filters"]]
        if {f for f, _ in lay["filters"]} - {h5py.h5z.FILTER_SHUFFLE, h5py.h5z.FILTER_DEFLATE}:
            raise ValueError(f"{name}: unknown filter in {lay['filters']}")
        root.create_array(name, shape=shape, chunks=chunks, dtype=dt, fill_value=fill, dimension_names=dims,
                          compressors=codecs or None, filters=None, serializer=BytesCodec(endian="little"),
                          attributes=attrs | {"_FillValue": FillValueCoder.encode(fill, dt)})

    lead_dims = [d for d in ("time", "step") if d in ds.dims]
    dim_of = horizontal_dims(files)
    lead_shape = [ds.sizes[d] for d in lead_dims]
    for kind, names in md.SOURCES.items():
        lay = files[kind, PARTS[0]]["layout"]
        for n in names:
            v = lay[n]
            dims = [dim_of[v["shape"][1]]] + ([md.LAYER] if len(v["shape"]) == 3 else [])
            chunks = v["chunks"][1:]
            if split(kind) > 1:
                if v["filters"] or chunks[0] % split(kind):
                    raise ValueError(f"{n}: cannot split its chunks")
                chunks = [chunks[0] // split(kind)]
            add(md.store_name(n), v, lead_dims + dims, lead_shape + v["shape"][1:], [1] * len(lead_dims) + chunks,
                md.attributes(kind, n, dims, np.dtype(v["dtype"])))
    for n, (kind, _, dims, _) in md.STATIC.items():
        info = files[kind, PARTS[0]]
        v = info["layout"][n]
        add(n, v, list(dims), v["shape"], v["shape"], md.static_attributes(n))
        off, size = info["static"][n]
        store.set_virtual_ref(f"{n}/c/" + "/".join("0" * len(dims)), SRC + info["path"], offset=off, length=size)


def horizontal_dims(files):
    """{length: dimension} of nodes, faces and edges."""
    lay = files["fields.out2d", PARTS[0]]["layout"]
    return {lay[f"SCHISM_hgrid_{x}_x"]["shape"][0]: d for x, d in (("node", md.NODE), ("face", md.FACE), ("edge", md.EDGE))}


def write_refs(store, scanned, hours_, offset, lead_grid):
    """References of [(run, index into LEADS)], in the order of the leading (time) or (time, step) chunks."""
    for kind, names in md.SOURCES.items():
        k = split(kind)
        for n in names:
            off, size, loc = [], [], []
            for run, i in hours_:
                info = scanned[run][kind, PARTS[i // FILE_H]]
                o, s = (x[i % FILE_H].ravel() for x in info["refs"][n])
                if k > 1:
                    s = np.repeat(s // np.uint64(k), k)
                    o = np.repeat(o, k) + np.tile(np.arange(k, dtype="u8"), o.size) * s
                off.append(o)
                size.append(s)
                loc += [SRC + info["path"]] * o.size
            grid = (off[0].size,) + (1,) * (len(info["layout"][n]["shape"]) - 2)
            bad = store.set_virtual_refs_arr(md.store_name(n), (*lead_grid, *grid), loc, np.concatenate(off),
                                             np.concatenate(size), arr_offset=(*offset, *[0] * len(grid)))
            if bad:
                raise ValueError(f"{n}: {len(bad)} references rejected")


def set_time_axis(store, n, coords):
    """Resize every array with a `time` dimension to n and rewrite the 1-D time coordinates."""
    root = zarr.open_group(store, mode="r+")
    for _, arr in root.arrays():
        d = arr.metadata.dimension_names or ()
        if "time" in d:
            arr.resize(tuple(n if x == "time" else s for x, s in zip(d, arr.shape)))
    for name, values in coords.items():
        root[name][:] = values


def stored(repo):
    try:
        ds = xr.open_zarr(repo.readonly_session("main").store, consolidated=False, chunks=None, decode_timedelta=True)
    except (zarr.errors.GroupNotFoundError, FileNotFoundError):
        return None
    return ds if "source_layout" in ds.attrs else None


def sync_attributes(repo, name):
    """Bring the attributes of a stored repository in line with metadata.py; values and references stay as they are."""
    if stored(repo) is None:
        return
    s = repo.writable_session("main")
    root = zarr.open_group(s.store, mode="r+")
    want = {**md.TOPOLOGY, "crs": md.CRS, **{n: md.static_attributes(n) for n in md.STATIC}}
    for kind, names in md.SOURCES.items():
        for n in names:
            arr = root[md.store_name(n)]
            dims = [d for d in arr.metadata.dimension_names if d not in ("time", "step")]
            want[md.store_name(n)] = md.attributes(kind, n, dims, arr.dtype)
    changed = []
    for n, a in want.items():
        now = dict(root[n].attrs)
        a = a | {k: now[k] for k in ("_FillValue",) if k in now}
        if now != a:
            root[n].attrs.put(a)
            changed.append(n)
    if changed:
        log(f"{name}: new attributes on {', '.join(changed)}, {s.commit('update attributes from metadata.py')}")


def finish(session, sig, latest, message):
    zarr.open_group(session.store, mode="r+").attrs.update(
        source_layout=sig[0], source_mesh=sig[1], latest_run=latest)
    return session.commit(message)


def signature_of(ds):
    return None if ds is None else (ds.attrs["source_layout"], ds.attrs["source_mesh"])


def update_fmrc(repo, scan, all_runs):
    old = stored(repo)
    have = [] if old is None else [run_name(t) for t in old.time.values]
    new = [r for r in all_runs if r not in have]
    if not new:
        return log("fmrc: up to date")
    if have and new[0] < have[-1]:
        raise SystemExit(f"run {new[0]} is older than the newest stored run {have[-1]}: rebuild the store")
    scanned = scan(new)
    sig = check_signatures(scanned, signature_of(old))
    refs = [reference_time(r) for r in have + new]
    s = repo.writable_session("main")
    if have:
        set_time_axis(s.store, len(refs), {"time": hours(refs)})
    else:
        create_arrays(s.store, {
            "time": ("time", pd.DatetimeIndex(refs), {"standard_name": "forecast_reference_time",
                                                      "long_name": "cycle time: end of the nowcast"}),
            "step": ("step", pd.to_timedelta(LEADS, "h"), {
                "standard_name": "forecast_period", "long_name": "lead time, nowcast up to 0"})}, scanned[new[0]])
    write_refs(s.store, scanned, [(r, i) for r in new for i in range(len(LEADS))], (len(have), 0),
               (len(new), len(LEADS)))
    log(f"fmrc: +{len(new)} runs, {len(refs)} total, {finish(s, sig, new[-1], f'runs {new[0]}..{new[-1]}')}")


def update_best(repo, scan, all_runs):
    series = best_series(all_runs)
    old, keep = stored(repo), 0
    if old is not None:
        was = list(zip(pd.to_datetime(old.time.values), map(run_name, old.reference_time.values),
                       np.searchsorted(LEADS, old.step.values / np.timedelta64(1, "h"))))
        while keep < min(len(was), len(series)) and was[keep] == series[keep]:
            keep += 1
        if keep == len(was) == len(series):
            return log("best: up to date")
    if old is not None and series[-1][0] < was[-1][0]:
        raise SystemExit(f"best: refusing to cut the series from {was[-1][0]} back to {series[-1][0]}")
    todo = series[keep:]
    scanned = scan(sorted({r for _, r, _ in todo}))
    sig = check_signatures(scanned, signature_of(old))
    times, refs = [x[0] for x in series], [reference_time(x[1]) for x in series]
    leads = LEADS[[x[2] for x in series]]
    s = repo.writable_session("main")
    if old is not None:
        # cut back first: this drops the references of the old forecast tail
        set_time_axis(s.store, keep, {})
        set_time_axis(s.store, len(series), {"time": hours(times), "reference_time": hours(refs), "step": leads})
    else:
        create_arrays(s.store, {
            "time": ("time", pd.DatetimeIndex(times), {"standard_name": "time", "axis": "T"}),
            "reference_time": ("time", pd.DatetimeIndex(refs), {
                "standard_name": "forecast_reference_time", "long_name": "cycle time of the run this hour comes from"}),
            "step": ("time", pd.to_timedelta(leads, "h"), {
                "standard_name": "forecast_period", "long_name": "lead time in the run this hour comes from"})},
            scanned[all_runs[0]])
    write_refs(s.store, scanned, [(r, i) for _, r, i in todo], (keep,), (len(todo),))
    done = finish(s, sig, all_runs[-1], f"best estimate {times[0]} .. {times[-1]}")
    log(f"best: kept {keep}, wrote {len(todo)}, {len(series)} hours {times[0]} .. {times[-1]}, {done}")


STORES = {"stofs3d-atl-fmrc": (update_fmrc, 4), "stofs3d-atl-best": (update_best, 96)}


def open_repo(storage, create, time_split):
    cfg = icechunk.RepositoryConfig.default()
    cfg.set_virtual_chunk_container(
        icechunk.VirtualChunkContainer(SRC, icechunk.s3_store(region="us-east-1", anonymous=True)))
    # split manifests along time, so a read or a daily update touches only some of the references
    cfg.manifest = icechunk.ManifestConfig(splitting=icechunk.ManifestSplittingConfig.from_dict(
        {icechunk.ManifestSplitCondition.AnyArray():
         {icechunk.ManifestSplitDimCondition.DimensionName("time"): time_split}}))
    auth = icechunk.containers_credentials({SRC: icechunk.s3_anonymous_credentials()})
    if icechunk.Repository.exists(storage):
        return icechunk.Repository.open(storage, cfg, authorize_virtual_chunk_access=auth)
    if not create:
        raise SystemExit("no repository there; pass --create to build it from scratch")
    repo = icechunk.Repository.create(storage, cfg, authorize_virtual_chunk_access=auth)
    repo.save_config()
    return repo


def storage_for(args, name):
    if args.local:
        return icechunk.local_filesystem_storage(f"{args.local}/{name}")
    # AWS_ENDPOINT_URL must stay unset: it would also redirect the anonymous reads of NOAA's bucket
    k = [os.environ.get(f"AWS_{x}") for x in ("ACCESS_KEY_ID", "SECRET_ACCESS_KEY", "SESSION_TOKEN")]
    if not (k[0] and k[1]):
        raise SystemExit("no credentials: set AWS_ACCESS_KEY_ID, AWS_SECRET_ACCESS_KEY and AWS_SESSION_TOKEN")
    return icechunk.s3_storage(bucket=args.bucket, prefix=f"{args.prefix}/{name}", region="us-east-1",
                               endpoint_url=args.endpoint, access_key_id=k[0], secret_access_key=k[1],
                               session_token=k[2], force_path_style=True)


def expire_old(repo, days):
    """Drop snapshots older than `days` and the manifests only they used; the newest snapshot always stays."""
    cutoff = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=days)
    expired, gc = repo.expire_snapshots(cutoff), repo.garbage_collect(cutoff)
    log(f"expired {len(expired)} snapshots; deleted {gc.manifests_deleted} manifests, {gc.bytes_deleted / 1e6:.0f} MB")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--bucket", default="ocean-icechunks")
    ap.add_argument("--prefix", default="noaa-stofs-3d", help="folder of the two stores in the bucket")
    ap.add_argument("--endpoint", default="https://data.source.coop")
    ap.add_argument("--local", help="write to this local folder instead (for testing); creates the stores if needed")
    ap.add_argument("--create", action="store_true", help="create the repositories if they do not exist")
    ap.add_argument("--expire-days", type=int, help="after writing, expire snapshots older than this many days")
    ap.add_argument("--max-runs", type=int, help="use only the first N runs (for testing)")
    ap.add_argument("--batch-size", type=int, default=16, help="runs per commit")
    ap.add_argument("--workers", type=int, default=32, help="processes reading file headers")
    args = ap.parse_args()
    runs, bad = list_runs()
    runs = runs[:args.max_runs]
    log(f"{len(runs)} complete runs {runs[0]}..{runs[-1]}; incomplete, skipped: {bad}")
    repos = {n: open_repo(storage_for(args, n), args.create or bool(args.local), split_)
             for n, (_, split_) in STORES.items()}
    for n, repo in repos.items():
        sync_attributes(repo, n)
    scan = Scanner(args.workers)
    # each commit adds one batch of runs to those stored, and an interrupted first build can resume
    old = [stored(r) for r in repos.values()]
    latest = [None if ds is None else ds.attrs["latest_run"] for ds in old]
    for end in batch_ends(runs, None if None in latest else min(latest), args.batch_size):
        for (n, (update, _)), have in zip(STORES.items(), latest):
            if have is None or runs[end - 1] >= have:       # never offer a store fewer runs than it holds
                update(repos[n], scan, runs[:end])
        scan.forget()
    if args.expire_days:
        for repo in repos.values():
            expire_old(repo, args.expire_days)


if __name__ == "__main__":
    main()
