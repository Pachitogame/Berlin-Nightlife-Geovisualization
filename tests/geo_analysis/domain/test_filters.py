import pandas as pd

from osm_berlin.geo_analysis.domain.filters import filter_category


def test_filter_category_finds_matching_rows():
    df = pd.DataFrame({
        "name": ["Venue A", "Venue B", "Venue C"],
        "amenity": ["bar;pub", "nightclub", "restaurant"]
    })

    result = filter_category(df, "amenity", "bar")

    assert list(result["name"]) == ["Venue A"]