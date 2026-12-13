import os
import json

import numpy                         as np
import pandas                        as pd
import geopandas                     as gpd
import folium
from folium.plugins                  import HeatMap, MarkerCluster
from branca.colormap                 import LinearColormap
import streamlit                     as st
from streamlit_folium                import st_folium

import core.HelperTools              as ht
import core.chat                     as chat
from config                          import pdict as CFG      # only for CRS and thresholds


# =============================================================================
# 1) Loading
# =============================================================================
@st.cache_data
def load_areas(file, key):
    """Polygons (PLZ or Bezirk) from WKT csv -> GeoDataFrame (one row per area, EPSG:4326)"""
    # read "datasets/" + file (sep=";"), geometry via gpd.GeoSeries.from_wkt, set the CRS,
    #       keep only column <key> + geometry, make sure every area appears only once (dissolve)
    df = pd.read_csv("datasets/" + file, sep=";")
    geom = gpd.GeoSeries.from_wkt(df["geometry"], crs=CFG["crs_geo"])
    gdf = gpd.GeoDataFrame(df[[key]], geometry=geom, crs=CFG["crs_geo"])

    return gdf.dissolve(by=key).reset_index()


@st.cache_data
def load_osm_points(file):
    """OSM csv (written by download_osm.py) -> GeoDataFrame of Points (EPSG:4326)"""
    # read the csv (sep=";", keep "addr:postcode" as string), drop rows without lat / lon,
    #       geometry = gpd.points_from_xy(lon, lat)   <- order: x = longitude, y = latitude!
    df = pd.read_csv("datasets/" + file, sep=";", dtype={"addr:postcode": str})
    df = df.dropna(subset=["lat", "lon"]).reset_index(drop=True)

    return gpd.GeoDataFrame(df, geometry=gpd.points_from_xy(df["lon"], df["lat"]), crs=CFG["crs_geo"])



@ht.timer
def preprop_resid(dfr):
    """Preprocessing plz_einwohner.csv: only PLZ and residents, only Berlin range"""
    d = dfr.loc[:, ["plz", "einwohner"]].rename(columns={"plz": "PLZ", "einwohner": "Einwohner"})
    return d[(d["PLZ"] > 10000) & (d["PLZ"] < 14200)].reset_index(drop=True)


# =============================================================================
# 2) Spatial join and category filter
# =============================================================================
def assign_area(gdf_points, gdf_areas, key):
    """Spatial join: adds column <key> (PLZ / Bezirk) to every point. NaN = outside of all areas.
    Points exactly on a border can match twice -> only the first match is kept."""
    # gpd.sjoin(..., how="left", predicate="within"), remove duplicated index entries,
    #       drop the helper column "index_right"
    joined = gpd.sjoin(gdf_points, gdf_areas[[key, "geometry"]], how="left", predicate="within")
    joined = joined[~joined.index.duplicated(keep="first")]

    return joined.drop(columns="index_right")


def _split_values(series):
    """'italian;pizza' -> ['italian', 'pizza'] (empty list if missing)"""
    return series.fillna("").astype(str).str.split(";").apply(lambda v: [x.strip() for x in v if x.strip()])


def category_options(gdf, col, n=10):
    """The n most frequent values of a (multi-valued) attribute, for the dependent menu"""
    # use _split_values, explode, value_counts. Return [] if the column does not exist.
    if col not in gdf.columns:
        return []
    values = _split_values(gdf[col]).explode().dropna()

    return values.value_counts().head(n).index.tolist()


def filter_category(gdf, col, category):
    """Keeps objects that have <category> among their values (cuisine=italian;pizza counts for both)"""
    # "All" -> return gdf unchanged
    if category == "All" or col not in gdf.columns:
        return gdf
    mask = _split_values(gdf[col]).apply(lambda values: category in values)
    
    return gdf[mask]


# =============================================================================
# 3) Indicators
# =============================================================================
def residents_by_area(df_res, gdf_plz, gdf_dis, key):
    """Residents per PLZ or per Bezirk (columns <key>, Einwohner)."""
    #  key == "PLZ": merge the PLZ polygons with df_res.
    #       key == "Bezirk": assign every PLZ (by its centre, computed in CFG["crs_metric"]) to a Bezirk
    #       (gpd.sjoin_nearest) and sum the residents per Bezirk. Write down this approximation!
    if key == "PLZ":
        return gdf_plz[["PLZ"]].merge(df_res, on="PLZ", how="left")
    centres = gdf_plz.to_crs(CFG["crs_metric"])[["PLZ", "geometry"]].copy()
    centres["geometry"] = centres.geometry.centroid
    districts = gdf_dis.to_crs(CFG["crs_metric"])[["Bezirk", "geometry"]]
    joined = gpd.sjoin_nearest(centres, districts, how="left")
    joined = joined[~joined.index.duplicated(keep="first")]
    joined = joined.merge(df_res, on="PLZ", how="left")

    return joined.groupby("Bezirk", as_index=False)["Einwohner"].sum()


def aggregate(gdf_points, gdf_areas, key, indicator, residents):
    """One row per area (also areas without objects = 0) with columns count, area_km2, Einwohner, value"""
    # count points per area; start from the POLYGONS (left merge) so that empty areas get 0
    #       area_km2: area in CFG["crs_metric"] / 1e6
    #       value   : "Number" | "Number per km2" | "Number per 10,000 residents"
    #                 (no value, NaN, if Einwohner < CFG["min_residents"])
    counts = gdf_points.dropna(subset=[key]).groupby(key).size().rename("count").reset_index()
    agg = gdf_areas[[key, "geometry"]].merge(counts, on=key, how="left")
    agg["count"] = agg["count"].fillna(0).astype(int)
    agg["area_km2"] = agg.geometry.to_crs(CFG["crs_metric"]).area / 1e6
    agg = agg.merge(residents, on=key, how="left")

    if indicator == "Number":
        agg["value"] = agg["count"].astype(float)
    elif indicator == "Number per km2":
        agg["value"] = agg["count"] / agg["area_km2"]
    else:
        enough = agg["Einwohner"] >= CFG["min_residents"]
        agg["value"] = (agg["count"] / agg["Einwohner"] * 10000).where(enough)
        
    return agg


# =============================================================================
# 4) Data quality
# =============================================================================
def quality_report(gdf_points, gdf_areas, subcat=None):
    """Automatic checks of one OSM file. Expects column 'PLZ' (from assign_area). Returns DataFrame."""
    # (see Task 5): number of objects, share without name, share without <subcat>,
    #      near-duplicates (same name, closer than CFG["dup_distance_m"] metres - compute in CFG["crs_metric"]),
    #      points outside Berlin (PLZ is NaN), implausible coordinates (CFG["berlin_lat"], CFG["berlin_lon"]),
    #      share of objects with addr:postcode and how often it equals the PLZ of the spatial join,
    #      number of PLZ areas without any object.
    #      Return a DataFrame with the columns "Check" and "Result".
    n = len(gdf_points)

    def share(mask):
        return f"{int(mask.sum())} ({100 * mask.mean():.1f} %)" if n else "n/a"

    rows = [("Number of objects", n)]

    
    rows.append(("Without name", share(gdf_points["name"].isna())))
    if subcat and subcat in gdf_points.columns:
        rows.append((f"Without {subcat}", share(gdf_points[subcat].isna())))


    named = gdf_points.dropna(subset=["name"])
    pm = named.to_crs(CFG["crs_metric"])[["name", "geometry"]].copy()
    pm["name"] = pm["name"].str.lower().str.strip()
    buf = pm.copy()
    buf["geometry"] = buf.geometry.buffer(CFG["dup_distance_m"])
    pairs = gpd.sjoin(buf, pm, predicate="intersects")
    pairs = pairs[(pairs["name_left"] == pairs["name_right"]) & (pairs.index != pairs["index_right"])]
    rows.append((f"Near-duplicates (same name, < {CFG['dup_distance_m']} m), pairs", len(pairs) // 2))

    rows.append(("Outside Berlin (no PLZ)", share(gdf_points["PLZ"].isna())))
    bad = ~gdf_points["lat"].between(*CFG["berlin_lat"]) | ~gdf_points["lon"].between(*CFG["berlin_lon"])
    rows.append(("Implausible coordinates", share(bad)))

    if "addr:postcode" in gdf_points.columns:
        has_pc = gdf_points["addr:postcode"].notna()
        rows.append(("With addr:postcode", share(has_pc)))
        both = gdf_points[has_pc & gdf_points["PLZ"].notna()]
        if len(both):
            same = both["addr:postcode"].str.strip() == both["PLZ"].astype(int).astype(str)
            rows.append(("addr:postcode equals PLZ of the join", share(same)))

    empty = ~gdf_areas["PLZ"].isin(gdf_points["PLZ"].dropna())
    rows.append(("PLZ areas without any object", f"{int(empty.sum())} of {len(gdf_areas)}"))

    return pd.DataFrame(rows, columns=["Check", "Result"]).astype({"Result": str})


# =============================================================================
# 5) Map
# =============================================================================
def make_map(gdf_points, gdf_agg, maptype, key="PLZ", colors=("yellow", "red"), caption="Value"):
    """Folium map: choropleth (areas), heatmap or marker clusters (single points)"""
    m = folium.Map(location=[52.52, 13.40], zoom_start=10, tiles="OpenStreetMap")

    if maptype == "Choropleth":
        # LinearColormap(colors, vmin, vmax) from the column "value"; areas with value NaN -> grey.
        #       ONE folium.GeoJson layer (gdf_agg.to_json()) with style_function and tooltip. Add the legend.
        gdf = gdf_agg.copy()
        gdf["value"] = gdf["value"].round(2)
        gdf["area_km2"] = gdf["area_km2"].round(2)
        vals = gdf["value"].dropna()
        vmin, vmax = (vals.min(), vals.max()) if len(vals) else (0.0, 1.0)
        if vmin == vmax:
            vmax = vmin + 1
        cmap = LinearColormap(list(colors), vmin=vmin, vmax=vmax, caption=caption)

        def style(feature):
            v = feature["properties"]["value"]
            return {"fillColor": "#bdbdbd" if v is None else cmap(v),   # grey = no value
                    "color": "#555555", "weight": 0.7, "fillOpacity": 0.7}

        folium.GeoJson(gdf.to_json(), style_function=style,
                       tooltip=folium.GeoJsonTooltip(fields=[key, "count", "value"],
                                                     aliases=[key, "Objects", caption])).add_to(m)
        cmap.add_to(m)

    elif maptype == "Heatmap":
        # HeatMap([[lat, lon], ...])        <- Folium wants [lat, lon]
        coords = gdf_points[["lat", "lon"]].dropna().values.tolist()     # Folium wants [lat, lon]
        HeatMap(coords, radius=10, blur=15).add_to(m)

    else:   # Point map (clusters)
        #MarkerCluster with one marker per point, name as tooltip
        cluster = MarkerCluster().add_to(m)
        for lat, lon, name in zip(gdf_points["lat"], gdf_points["lon"], gdf_points["name"]):
            folium.Marker([lat, lon], tooltip=name if pd.notna(name) else "(no name)").add_to(cluster)
    
    return m


# =============================================================================
# 6) Streamlit app
# =============================================================================
@st.cache_data(show_spinner="Loading data and assigning areas ...")
def prepare_source(label, pdict):
    """Loads one OSM source, assigns PLZ and Bezirk (spatial join) and runs the quality check"""
    cfg = pdict["sources"][label]
    plz = load_areas(pdict["file_plz"], "PLZ")
    dis = load_areas(pdict["file_dis"], "Bezirk")
    pts = load_osm_points(cfg["file"])
    pts = assign_area(pts, plz, "PLZ")
    pts = assign_area(pts, dis, "Bezirk")
    return pts, plz, dis, quality_report(pts, plz, cfg["subcat"])


def _download_date(pdict, label):
    path = "datasets/" + pdict["file_info"]
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            return json.load(f).get(label, "unknown")
    return "unknown"


@ht.timer
def make_streamlit_app(pdict, df_residents):
    """Makes Streamlit App: OSM data of Berlin, controlled by pull-down menus"""
    st.set_page_config(page_title="OpenStreetMap Berlin", layout="wide")
    st.title("OpenStreetMap Berlin: Places and Supply")

    # ---- Menu 1: data source ------------------------------------------------
    src = st.sidebar.selectbox("Data source", list(pdict["sources"].keys()))
    cfg = pdict["sources"][src]
    if not os.path.exists("datasets/" + cfg["file"]):
        st.error("File datasets/" + cfg["file"] + " not found. Run:  python download_osm.py \"" + src + "\"")
        return
    pts, plz, dis, quality = prepare_source(src, pdict)

    # ---- Menu 2: category filter (depends on menu 1) ------------------------
    # options = ["All"] + category_options(...); use key="cat_" + src so the menu resets with the source
    cat_col = cfg["subcat"]
    options = ["All"] + category_options(pts, cat_col, pdict["top_n_category"])
    cat = st.sidebar.selectbox("Category filter (" + cat_col + ")", options, key="cat_" + src)

    # ---- Menus 3-5 ----------------------------------------------------------
    area_label = st.sidebar.selectbox("Area unit", list(pdict["areas"].keys()))
    ind        = st.sidebar.selectbox("Indicator", pdict["indicators"])
    mtype      = st.sidebar.selectbox("Map type", pdict["maptypes"])
    
    # optional menu 6: colour scale (only for the choropleth)
    colorscale = st.sidebar.selectbox("Colour scale (choropleth)", list(pdict["colorscales"].keys()))


    # key (PLZ / Bezirk) and the matching polygons, filter by category, stop with st.warning if empty,
    #       residents_by_area, aggregate
    key   = pdict["areas"][area_label]
    areas = plz if key == "PLZ" else dis
    pts_f = filter_category(pts, cat_col, cat)
    if pts_f.empty:
        st.warning("No objects for this selection.")
        return
    residents = residents_by_area(df_residents, plz, dis, key)
    agg = aggregate(pts_f, areas, key, ind, residents)

    # key figures with st.metric: objects shown, areas without any object, area with the highest value
    n_empty = int((agg["count"] == 0).sum())
    if agg["value"].notna().any():
        top = agg.loc[agg["value"].idxmax()]
        top_txt = f"{top[key]} ({top['value']:.1f})"
    else:
        top_txt = "n/a"
    c1, c2, c3 = st.columns(3)
    c1.metric("Objects shown", len(pts_f))
    c2.metric("Areas without any object", f"{n_empty} of {len(agg)}")
    c3.metric("Highest value (" + key + ")", top_txt)

    # map with st_folium(m, width=1000, height=600, returned_objects=[])
    m = make_map(pts_f, agg, mtype, key, pdict["colorscales"][colorscale], ind)
    st_folium(m, width=1000, height=600, returned_objects=[])
    
    # st.caption with "© OpenStreetMap contributors" and _download_date(pdict, src)
    st.caption("© OpenStreetMap contributors  ·  OSM data downloaded: " + _download_date(pdict, src))    
    
    # expander "Top 3 areas and data table" with st.dataframe and st.download_button (CSV)
    table = agg.drop(columns="geometry").sort_values("value", ascending=False, na_position="last")
    with st.expander("Top 3 areas and data table"):
        st.write("Top 3 by '" + ind + "':")
        st.dataframe(table.head(3), hide_index=True)
        st.write("All areas:")
        st.dataframe(table, hide_index=True)
        st.download_button("Download CSV", table.to_csv(index=False, sep=";").encode("utf-8"),
                           file_name="osm_" + src.lower().replace(" ", "_") + "_" + key + ".csv",
                           mime="text/csv")
    
    
    # expander "Data quality" showing the quality DataFrame
    with st.expander("Data quality"):
            st.dataframe(quality, hide_index=True)

    # ---- Chat assistant (LLM) - provided, see core/chat.py -------------------
    # Needs the variables src, cat, area_label, ind, mtype, key, pts_f, agg, quality from your code above.
    ctx = chat.build_context(src, cat, area_label, ind, mtype, key, pts_f, agg, quality)
    chat.render_chat(ctx, pdict)
