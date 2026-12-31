"""CF-1.11 and UGRID-1.0 metadata for the STOFS-3D-Atlantic stores.

NOAA's files carry only part of it: `field2d` has no mesh topology, a `coordinates` attribute naming `time`, and
invented standard names; the native SCHISM files have a topology variable but few units, no standard names and
flag variables without flags. Everything here replaces the attributes of the source files; no value is changed.
"""
NODE, FACE, EDGE = "nSCHISM_hgrid_node", "nSCHISM_hgrid_face", "nSCHISM_hgrid_edge"
MAXNODES, TRI, LAYER = "nMaxSCHISM_hgrid_face_nodes", "nSCHISM_hgrid_tri", "nSCHISM_vgrid_layers"
MESH, TRIMESH = "SCHISM_hgrid", "SCHISM_hgrid_triangles"
XY = {NODE: "SCHISM_hgrid_node_x SCHISM_hgrid_node_y", FACE: "SCHISM_hgrid_face_x SCHISM_hgrid_face_y",
      EDGE: "SCHISM_hgrid_edge_x SCHISM_hgrid_edge_y"}
LOCATION = {NODE: "node", FACE: "face", EDGE: "edge"}
GEOID = "The geoid is xGEOID20B."

TOPOLOGY = {
    MESH: {
        "long_name": "Topology of the SCHISM mesh (triangles and quadrilaterals)",
        "cf_role": "mesh_topology", "topology_dimension": 2,
        "node_coordinates": XY[NODE], "face_coordinates": XY[FACE], "edge_coordinates": XY[EDGE],
        "face_node_connectivity": "SCHISM_hgrid_face_nodes", "edge_node_connectivity": "SCHISM_hgrid_edge_nodes",
        "face_dimension": FACE, "edge_dimension": EDGE},
    TRIMESH: {
        "long_name": "Topology of the same nodes with every quadrilateral split into two triangles",
        "cf_role": "mesh_topology", "topology_dimension": 2, "node_coordinates": XY[NODE],
        "face_node_connectivity": "SCHISM_hgrid_triangle_nodes", "face_dimension": TRI},
}
CRS = {"long_name": "Coordinate reference system (CRS) definition", "grid_mapping_name": "latitude_longitude",
       "longitude_of_prime_meridian": 0.0, "semi_major_axis": 6378137.0, "inverse_flattening": 298.257223563}


def _v(standard_name=None, units=None, long_name=None, **more):
    a = {"standard_name": standard_name, "long_name": long_name, "units": units, **more}
    return {k: v for k, v in a.items() if v is not None}


def _flag(long_name, meanings):
    return {"long_name": long_name, "flag_values": [0, 1], "flag_meanings": meanings}


def _pair(x, y, fmt, units, u="eastward", v="northward", **more):
    """Attributes of the two components of a vector; `fmt` has {} where the direction goes."""
    return {x: _v(fmt.format(u), units, **more), y: _v(fmt.format(v), units, **more)}


SEA_WATER = "{}_sea_water_velocity"
# Time-varying variables: name in the source file -> attributes. SCHISM runs with ics = 2 (longitude/latitude), so
# vector components are eastward and northward.
FIELD2D = {
    "zeta": _v("sea_surface_height_above_geoid", "m", "water level, missing at dry nodes", comment=GEOID),
    "temp_surface": _v("sea_surface_temperature", "degrees_C"),
    "temp_bottom": _v("sea_water_temperature_at_sea_floor", "degrees_C"),
    "salt_surface": _v("sea_surface_salinity", "1e-3", comment="Practical salinity, labelled psu by the provider."),
    "salt_bottom": _v("sea_water_practical_salinity_at_sea_floor", "1"),
    **_pair("uvel_surface", "vvel_surface", "surface_" + SEA_WATER, "m s-1"),
    **_pair("uvel_bottom", "vvel_bottom", SEA_WATER + "_at_sea_floor", "m s-1"),
    **_pair("uvel4.5", "vvel4.5", SEA_WATER, "m s-1", long_name="velocity 4.5 m below the free surface"),
    **_pair("uvel0.5", "vvel0.5", SEA_WATER, "m s-1", long_name="velocity 0.5 m below the free surface"),
}
OUT2D = {
    "elevation": _v("sea_surface_height_above_geoid", "m", "water level, including dry nodes", comment=GEOID),
    "dryFlagNode": _flag("wet or dry node", "wet dry"),
    "dryFlagElement": _flag("wet or dry face", "wet dry"),
    "dryFlagSide": _flag("wet or dry edge", "wet dry"),
    "isolatedPondNode": _flag("isolated pond node mask", "not_isolated_pond isolated_pond"),
    "airPressure": _v("air_pressure_at_mean_sea_level", "Pa"),
    "evaporationRate": _v("water_evapotranspiration_flux", "kg m-2 s-1"),
    "precipitationRate": _v("precipitation_flux", "kg m-2 s-1"),
    **_pair("windSpeedX", "windSpeedY", "{}_wind", "m s-1", long_name="wind velocity at 10 m"),
    "windStressX": _v(None, "m2 s-2", "eastward wind stress divided by water density"),
    "windStressY": _v(None, "m2 s-2", "northward wind stress divided by water density"),
    "depthAverageVelX": _v(None, "m s-1", "depth-averaged eastward sea water velocity"),
    "depthAverageVelY": _v(None, "m s-1", "depth-averaged northward sea water velocity"),
}
FIELDS3D = {
    **_pair("horizontalVelX", "horizontalVelY", SEA_WATER, "m s-1"),
    "verticalVelocity": _v("upward_sea_water_velocity", "m s-1"),
    "temperature": _v("sea_water_temperature", "degrees_C"),
    "salinity": _v("sea_water_practical_salinity", "1"),
    "diffusivity": _v("ocean_vertical_tracer_diffusivity", "m2 s-1"),
    "zCoordinates": _v("altitude", "m", "height of the layer interfaces above the geoid", positive="up",
                       comment=GEOID),
}
# Time-invariant variables, stored once: name in the store -> (file, name in the file, dims, attributes)
_LON, _LAT = _v("longitude", "degrees_east"), _v("latitude", "degrees_north")
STATIC = {
    "SCHISM_hgrid_node_x": ("fields.out2d", None, (NODE,), _LON),
    "SCHISM_hgrid_node_y": ("fields.out2d", None, (NODE,), _LAT),
    "SCHISM_hgrid_face_x": ("fields.out2d", None, (FACE,), _LON),
    "SCHISM_hgrid_face_y": ("fields.out2d", None, (FACE,), _LAT),
    "SCHISM_hgrid_edge_x": ("fields.out2d", None, (EDGE,), _LON),
    "SCHISM_hgrid_edge_y": ("fields.out2d", None, (EDGE,), _LAT),
    "SCHISM_hgrid_face_nodes": ("fields.out2d", None, (FACE, MAXNODES), {
        "long_name": "nodes of each face, the fourth missing for triangles",
        "cf_role": "face_node_connectivity", "start_index": 1}),
    "SCHISM_hgrid_edge_nodes": ("fields.out2d", None, (EDGE, "two"), {
        "long_name": "nodes of each edge", "cf_role": "edge_node_connectivity", "start_index": 1}),
    "SCHISM_hgrid_triangle_nodes": ("field2d", "element", (TRI, "nvertex"), {
        "long_name": "nodes of each triangle", "cf_role": "face_node_connectivity", "start_index": 1}),
    "depth": ("fields.out2d", None, (NODE,), _v("sea_floor_depth_below_geoid", "m", positive="down", comment=GEOID)),
    "bottom_index_node": ("fields.out2d", None, (NODE,), {
        "long_name": "1-based index of the lowest valid layer at each node"}),
    "idmask": ("fields.out2d", None, (NODE,), {"long_name": "node mask applied by NOAA to elevation (1 = masked)"}),
}
# depth below the free surface of the velocities that have one
DEPTHS = {"depth_0p5m": 0.5, "depth_4p5m": 4.5}
SOURCES = {"field2d": FIELD2D, "fields.out2d": OUT2D, **{f"fields.{n}": {n: a} for n, a in FIELDS3D.items()}}


def store_name(name):
    """`uvel4.5` -> `uvel_4p5m`: CF names hold only letters, digits and underscores."""
    return f"{name[:4]}_{name[4:].replace('.', 'p')}m" if "." in name else name


def attributes(kind, name, dims, dtype):
    """All attributes of one time-varying variable, `dims` being its dimensions after time."""
    a = dict(SOURCES[kind][name])
    if "flag_values" in a:       # CF: same type as the variable
        a["flag_values"] = [float(x) if dtype.kind == "f" else x for x in a["flag_values"]]
    coords = XY[dims[0]]
    if LAYER in dims and name != "zCoordinates":
        coords += " zCoordinates"
    if "." in name:
        coords += f" depth_{name[4:].replace('.', 'p')}m"
    # field2d files come with the triangles, and viewers such as gridlook draw only triangles; the nodes are the same
    a |= {"mesh": TRIMESH if kind == "field2d" else MESH, "location": LOCATION[dims[0]], "coordinates": coords,
          "grid_mapping": "crs"}
    # field2d is already missing at dry nodes; the native files hold numbers there
    if dims[0] == NODE and kind != "field2d" and "flag_values" not in a and name not in (
            "airPressure", "evaporationRate", "precipitationRate", "windSpeedX", "windSpeedY"):
        a["ancillary_variables"] = "dryFlagNode"
    return a


def static_attributes(name):
    _, _, dims, attrs = STATIC[name]
    a = dict(attrs)
    if name in ("depth", "bottom_index_node", "idmask"):
        a |= {"mesh": MESH, "location": "node", "coordinates": XY[NODE], "grid_mapping": "crs"}
    return a


GLOBAL = {
    "Conventions": "CF-1.11 UGRID-1.0",
    "title": "NOAA STOFS-3D-Atlantic forecasts (SCHISM)",
    "institution": "NOAA National Ocean Service, with the Virginia Institute of Marine Science",
    "source": "SCHISM model output, s3://noaa-nos-stofs3d-pds/STOFS-3D-Atl/ (virtual references, bytes stay there)",
    "references": "https://registry.opendata.aws/noaa-nos-stofs3d/ http://ccrm.vims.edu/schismweb/",
}
