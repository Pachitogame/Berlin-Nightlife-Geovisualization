def _split_values(series):
    """Split semicolon-separated values into individual categories."""
    return (
        series.fillna("")
        .astype(str)
        .str.split(";")
        .apply(lambda v: [x.strip() for x in v if x.strip()])
    )


def filter_category(gdf, col, category):
    """Keep objects matching the selected category."""
    if category == "All" or col not in gdf.columns:
        return gdf

    mask = _split_values(gdf[col]).apply(
        lambda values: category in values
    )

    return gdf[mask]