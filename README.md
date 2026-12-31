# NOAA STOFS-3D-Atlantic (SCHISM) — virtual Icechunk stores with CF and UGRID metadata

Builds [Icechunk](https://icechunk.io) stores for the 3-D component of NOAA's Surge and Tide Operational Forecast
System for the Atlantic, [STOFS-3D-Atlantic](https://registry.opendata.aws/noaa-nos-stofs3d/), so that every run
opens as one lazy `xarray` dataset with CF-1.11 and UGRID-1.0 metadata. The stores are **virtual**: they hold Zarr
metadata and byte ranges of the NetCDF files in NOAA's public bucket `s3://noaa-nos-stofs3d-pds`. No data is copied.

It follows [necofs-provider](https://github.com/ocean-icechunks/necofs-provider) (metadata, forecast and
best-estimate stores) and [eccofs](https://github.com/ocean-icechunks/eccofs) (references computed from the file
headers, publishing from GitHub Actions).

> **Status:** the stores are not published yet. The addresses below are where the workflow will write them, see
> [Publishing](#publishing).

| Store | Dimensions | What it is |
|---|---|---|
| `ocean-icechunks/noaa-stofs-3d/stofs3d-atl-best` | `(time, …)` | One hourly series. Each hour comes from the newest run that has it: the nowcast for the past, then the latest forecast. `reference_time` and `step` say which run and lead. |
| `ocean-icechunks/noaa-stofs-3d/stofs3d-atl-fmrc` | `(time, step, …)` | Every run. `time` is the cycle time, 12:00 UTC on the run date, and `step` the lead from −23 to 96 h. Steps up to 0 are the nowcast. |

Both start with the run of **2026-08-17**, when NOAA changed the mesh (2,926,236 to 3,052,121 nodes) and added
variables. Earlier runs (this file layout goes back to 2024-05-14) would need stores of their own.

## Open a store

```python
import icechunk
import xarray as xr

URL = "https://data.source.coop/ocean-icechunks/noaa-stofs-3d/stofs3d-atl-best"
SOURCE = "s3://noaa-nos-stofs3d-pds/"

repo = icechunk.Repository.open(
    icechunk.http_storage(URL),      # or icechunk.local_filesystem_storage("/tmp/stofs/stofs3d-atl-best")
    authorize_virtual_chunk_access=icechunk.containers_credentials({SOURCE: icechunk.s3_anonymous_credentials()}),
)
ds = xr.open_zarr(repo.readonly_session("main").store, consolidated=False, chunks={}, decode_timedelta=True)

# two days of current 0.5 m below the surface, at the node nearest a buoy
lon, lat = ds.SCHISM_hgrid_node_x.values, ds.SCHISM_hgrid_node_y.values
node = int(((lon + 70.57) ** 2 * 0.54 + (lat - 42.53) ** 2).argmin())
u = ds.uvel_0p5m.isel(nSCHISM_hgrid_node=node).sel(time=slice("2026-12-20", "2026-12-21")).load()
```

## Variables

All variables share the nodes of one mesh: 3,052,121 nodes, 5,872,610 faces (triangles and 138,810 quadrilaterals)
and 8,924,888 edges. Names are the provider's, except that `uvel4.5` became `uvel_4p5m` (and so on), because CF
names cannot hold a dot.

| From | Variables | Chunk (one hour each) |
|---|---|---|
| `field2d` | `zeta`; `temp`, `salt`, `uvel`, `vvel` with `_surface` and `_bottom`; `uvel`, `vvel` with `_0p5m` and `_4p5m` below the free surface | 80,319 nodes, 0.6 MB, uncompressed |
| `fields.out2d` | `elevation`, wet/dry flags, `airPressure`, `evaporationRate`, `precipitationRate`, `windSpeedX/Y`, `windStressX/Y`, `depthAverageVelX/Y` | 1,017,374 nodes (as in the file) |
| `fields.*` | `horizontalVelX/Y`, `verticalVelocity`, `temperature`, `salinity`, `diffusivity`, `zCoordinates` | the whole mesh and all 49 levels, about 150 MB |

- **Point series:** use the `field2d` variables. NOAA compresses the 3-D files with one chunk per hour for the whole
  mesh, so reading a 3-D variable at one node costs about 150 MB per hour of output.
- **Vertical axis:** layer 0 is the bottom and the last layer the surface. `zCoordinates` holds the height of every
  layer interface above the geoid (xGEOID20B). Layers below `bottom_index_node` are missing.
- **Dry nodes:** `field2d` variables are missing there. The native variables hold numbers there; mask them with
  `dryFlagNode` (1 = dry), which their `ancillary_variables` attribute names.
- **Directions:** the model runs in longitude/latitude (`ics = 2`), so vector components are eastward and northward.

## CF and UGRID metadata

[`scripts/metadata.py`](scripts/metadata.py) replaces the attributes of the source files. No values are changed.

| In NOAA's files | In the stores |
|---|---|
| `field2d` has no mesh topology, and its connectivity splits the quadrilaterals | `field2d` variables use the native mesh, `SCHISM_hgrid`. The all-triangle connectivity is kept as a second topology, `SCHISM_hgrid_triangles`, for tools that only read triangles. |
| `SCHISM_hgrid` lacks `face_dimension` and `edge_dimension` | added |
| invented or missing standard names (`sea_surface_height_above_xgeoid20b`, `depth below XGEOID20B`) | names from the CF table, with the datum in `comment` |
| units `deg C`, `Degree C`, `psu`, `degree_E`, or none | `degrees_C`, `1` or `1e-3`, `degrees_east`, SI units |
| `coordinates = "time y x"` | the longitude and latitude of the node, face or edge, plus `zCoordinates` for 3-D variables |
| wet/dry flags without meanings | `flag_values`, `flag_meanings`, and `ancillary_variables` on the variables they apply to |
| fill value of `elevation` (−99999) given only as `missing_value` | `_FillValue` |

The metadata passes the UGRID test of the IOOS
[compliance-checker](https://github.com/ioos/compliance-checker). Its CF-1.11 test reports two things that come from
the checker not knowing UGRID: `cf_role` values that UGRID defines, and more than one longitude/latitude pair
(nodes, faces and edges).

## Build

```bash
pip install -r scripts/requirements.txt pytest        # Python 3.12 or newer
pytest tests                                          # offline
python scripts/build_stofs3d.py --local /tmp/stofs --max-runs 2
python scripts/check_store.py /tmp/stofs/stofs3d-atl-best
```

`build_stofs3d.py` reads the header of each of the 90 files of a run (not the data), checks that the file has the
hours its name says and the same layout as the runs already stored, compares samples of the mesh, and writes the byte
ranges. A run that is not complete yet is skipped. If NOAA changes the layout or the mesh again, the update stops with
an error instead of mixing two meshes. `check_store.py` compares values read through a store with values read straight
from NOAA's files.

## Publishing

The workflow [`update-stores.yml`](.github/workflows/update-stores.yml) signs in to Source Cooperative with this
repository's GitHub identity, as in `eccofs`. Before the first run:

1. Create the product `noaa-stofs-3d` in the `ocean-icechunks` organization on Source Cooperative.
2. Create a service account `stofs-3d-updates` with read and write access to it, and let it trust the `main` branch of
   `ocean-icechunks@330976724/noaa-stofs-3d@1519550007`. GitHub puts the two numeric IDs in the identity of
   repositories created after July 2026, and the sign-in is refused without them. If you use another account name,
   change `role-to-assume` in the workflow.
3. Run the workflow from the Actions tab with `create` ticked.
4. Uncomment the `schedule` in the workflow. The runs checked were complete between 19:58 and 20:12 UTC.

## Credits

Data: NOAA National Ocean Service, with the Virginia Institute of Marine Science, which develops
[SCHISM](http://ccrm.vims.edu/schismweb/).
