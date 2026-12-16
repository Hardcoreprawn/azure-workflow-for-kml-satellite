"""Tests for KML parsers — lxml fallback parser (§7.1).

Fiona parser requires GDAL, so we focus on lxml which is always available.
"""

from __future__ import annotations

import zipfile
from io import BytesIO

import pytest

from treesight.parsers import maybe_unzip
from treesight.parsers.lxml_parser import parse_kml_lxml


def _is_valid_serialized_polygon(coords: list[tuple[float, float]]) -> bool:
    """Check hull validity after the property's KML coordinate text round-trip."""
    from shapely.geometry import Polygon

    coordinate_text = " ".join(f"{lon},{lat},0" for lon, lat in coords)
    serialized_coords = [
        (float(parts[0]), float(parts[1])) for token in coordinate_text.split() for parts in (token.split(","),)
    ]
    polygon = Polygon(serialized_coords)
    return polygon.is_valid and not polygon.is_empty and polygon.area > 0


class TestLxmlParser:
    def test_ring_closure_does_not_mutate_input(self):
        from treesight.parsers import ensure_closed

        ring = [[0, 0], [1, 0], [1, 1]]
        closed = ensure_closed(ring)
        assert closed == [[0, 0], [1, 0], [1, 1], [0, 0]]
        assert ring == [[0, 0], [1, 0], [1, 1]]

    def test_parse_two_placemarks(self, sample_kml_bytes: bytes):
        features = parse_kml_lxml(sample_kml_bytes, source_file="sample.kml")
        assert len(features) == 2

    def test_first_feature_name(self, sample_kml_bytes: bytes):
        features = parse_kml_lxml(sample_kml_bytes, source_file="sample.kml")
        assert features[0].name == "Block A - Fuji Apple"

    def test_second_feature_name(self, sample_kml_bytes: bytes):
        features = parse_kml_lxml(sample_kml_bytes, source_file="sample.kml")
        assert features[1].name == "Block B - Macadamia"

    def test_extended_data_parsed(self, sample_kml_bytes: bytes):
        features = parse_kml_lxml(sample_kml_bytes, source_file="sample.kml")
        assert features[0].metadata.get("crop") == "apple"
        assert features[0].metadata.get("variety") == "fuji"

    def test_exterior_ring_vertex_count(self, sample_kml_bytes: bytes):
        features = parse_kml_lxml(sample_kml_bytes, source_file="sample.kml")
        # 5 coords (closed ring)
        assert len(features[0].geometry.parts[0].outer) == 5

    def test_coords_are_lon_lat(self, sample_kml_bytes: bytes):
        features = parse_kml_lxml(sample_kml_bytes, source_file="sample.kml")
        first = features[0].geometry.parts[0].outer[0]
        assert first[0] == pytest.approx(36.8)  # lon
        assert first[1] == pytest.approx(-1.3)  # lat

    def test_polygon_closed(self, sample_kml_bytes: bytes):
        features = parse_kml_lxml(sample_kml_bytes, source_file="sample.kml")
        coords = features[0].geometry.parts[0].outer
        assert coords[0] == coords[-1]

    def test_source_file_set(self, sample_kml_bytes: bytes):
        features = parse_kml_lxml(sample_kml_bytes, source_file="test.kml")
        assert all(f.source_file == "test.kml" for f in features)

    def test_feature_index_sequential(self, sample_kml_bytes: bytes):
        features = parse_kml_lxml(sample_kml_bytes, source_file="sample.kml")
        assert features[0].feature_index == 0
        assert features[1].feature_index == 1

    def test_crs_always_epsg4326(self, sample_kml_bytes: bytes):
        features = parse_kml_lxml(sample_kml_bytes, source_file="sample.kml")
        assert all(f.crs == "EPSG:4326" for f in features)

    def test_empty_kml_returns_empty(self):
        kml = b"""<?xml version="1.0" encoding="UTF-8"?>
        <kml xmlns="http://www.opengis.net/kml/2.2"><Document></Document></kml>"""
        assert parse_kml_lxml(kml) == []

    def test_description_parsed(self, sample_kml_bytes: bytes):
        features = parse_kml_lxml(sample_kml_bytes, source_file="sample.kml")
        assert features[0].description == "Test orchard block"

    def test_polygon_with_less_than_3_coords_is_rejected(self, fixture_bytes):
        with pytest.raises(ValueError, match="rings must be closed"):
            parse_kml_lxml(fixture_bytes("broken_degenerate_coords.kml"))

    def test_malformed_coordinate_cannot_silently_change_a_polygon(self, sample_kml_bytes: bytes):
        malformed = sample_kml_bytes.replace(b"36.81,-1.3,0", b"invalid,-1.3,0", 1)
        with pytest.raises(ValueError, match="Invalid KML coordinate"):
            parse_kml_lxml(malformed)

    @pytest.mark.parametrize(
        "namespace",
        [
            "http://www.opengis.net/kml/2.2",
            "http://earth.google.com/kml/2.2",
            "http://earth.google.com/kml/2.1",
            "http://earth.google.com/kml/2.0",
        ],
    )
    def test_parse_valid_kml_namespace_polygon(self, namespace: str):
        kml = f"""<?xml version="1.0" encoding="UTF-8"?>
                <kml xmlns="{namespace}">
                    <Document>
                        <Placemark>
                            <name>Legacy namespace block</name>
                            <Polygon>
                                <outerBoundaryIs>
                                    <LinearRing>
                                        <coordinates>
                                            36.8,-1.3,0 36.81,-1.3,0 36.81,-1.29,0 36.8,-1.29,0 36.8,-1.3,0
                                        </coordinates>
                                    </LinearRing>
                                </outerBoundaryIs>
                            </Polygon>
                        </Placemark>
                    </Document>
                </kml>""".encode()

        features = parse_kml_lxml(kml, source_file="valid-namespace.kml")

        assert len(features) == 1
        assert features[0].name == "Legacy namespace block"


def _make_kmz(kml_bytes: bytes, entry_name: str = "doc.kml") -> bytes:
    """Create an in-memory KMZ (ZIP) containing *kml_bytes* at *entry_name*."""
    buf = BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(entry_name, kml_bytes)
    return buf.getvalue()


@pytest.mark.parametrize("multipart", [False, True])
def test_fiona_keeps_all_rings_in_one_feature(monkeypatch, multipart: bool):
    from treesight.models.geometry import PolygonGeometry, PolygonPart
    from treesight.parsers.fiona_parser import parse_kml_fiona

    outer = ((0, 0), (5, 0), (5, 5), (0, 5), (0, 0))
    hole = ((1, 1), (2, 1), (2, 2), (1, 2), (1, 1))
    second_hole = ((3, 3), (4, 3), (4, 4), (3, 4), (3, 3))
    parts = (PolygonPart(outer=outer, inners=(hole, second_hole)),)
    if multipart:
        parts += (PolygonPart(outer=((1.2, 1.2), (1.8, 1.2), (1.8, 1.8), (1.2, 1.8), (1.2, 1.2))),)
    geometry = PolygonGeometry(parts=parts)
    monkeypatch.setattr(
        "treesight.parsers.fiona_parser._fiona_open_and_collect",
        lambda *args: [{"geometry": geometry.to_geojson(), "properties": {"Name": "Whole plot"}}],
    )

    features = parse_kml_fiona(b"<kml/>", source_file="whole.kml")
    assert len(features) == 1
    assert features[0].geometry == geometry
    assert features[0].name == "Whole plot"


def test_fiona_rejects_incomplete_position_instead_of_dropping_it():
    from treesight.parsers.fiona_parser import _normalise_ring

    with pytest.raises(ValueError, match="longitude and latitude"):
        _normalise_ring([(0, 0), (1,), (1, 1)])


class TestMaybeUnzip:
    """Tests for ``maybe_unzip`` — KMZ (ZIP) detection and extraction."""

    def test_plain_kml_passthrough(self, sample_kml_bytes: bytes):
        result = maybe_unzip(sample_kml_bytes)
        assert result == sample_kml_bytes

    def test_kmz_with_doc_kml(self, sample_kml_bytes: bytes):
        kmz = _make_kmz(sample_kml_bytes, "doc.kml")
        result = maybe_unzip(kmz)
        assert result == sample_kml_bytes

    def test_kmz_with_alternate_name(self, sample_kml_bytes: bytes):
        kmz = _make_kmz(sample_kml_bytes, "my_region.kml")
        result = maybe_unzip(kmz)
        assert result == sample_kml_bytes

    def test_kmz_prefers_doc_kml(self, sample_kml_bytes: bytes):
        """When both doc.kml and another .kml exist, doc.kml wins."""
        buf = BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("doc.kml", sample_kml_bytes)
            zf.writestr("other.kml", b"<kml/>")
        result = maybe_unzip(buf.getvalue())
        assert result == sample_kml_bytes

    def test_kmz_no_kml_raises(self, fixture_bytes):
        kmz = fixture_bytes("broken_kmz_no_kml.kmz")
        with pytest.raises(ValueError, match=r"no .kml file"):
            maybe_unzip(kmz)

    @pytest.mark.parametrize(
        ("fixture_name", "expected_count"),
        [
            ("sample.kml", 2),
            ("medium_50.kml", 50),
            ("monster_200.kml", 200),
            ("medium_50.kmz", 50),
            ("monster_200.kmz", 200),
        ],
    )
    def test_kml_and_kmz_round_trip_parse(self, fixture_name: str, expected_count: int, fixture_bytes):
        """KML/KMZ fixture bytes → maybe_unzip → parse_kml_lxml produces features."""
        payload = fixture_bytes(fixture_name)
        kml = maybe_unzip(payload)
        features = parse_kml_lxml(kml, source_file=fixture_name)
        assert len(features) == expected_count


# ---------------------------------------------------------------------------
# Zip-bomb / decompression-bomb protection
# ---------------------------------------------------------------------------


class TestZipBombProtection:
    """Tests for ``maybe_unzip`` rejection of malicious archives."""

    def test_rejects_zip_bomb(self):
        """Archive whose decompressed content exceeds the limit is rejected."""
        from treesight.constants import MAX_KMZ_DECOMPRESSED_BYTES

        oversized = b"A" * (MAX_KMZ_DECOMPRESSED_BYTES + 1)
        kmz = _make_kmz(oversized, "doc.kml")
        with pytest.raises(ValueError, match=r"[Dd]ecompressed size"):
            maybe_unzip(kmz)

    def test_rejects_high_compression_ratio(self, fixture_bytes):
        """Archive with suspiciously high compression ratio is rejected."""
        kmz = fixture_bytes("broken_kmz_zip_bomb.kmz")

        with pytest.raises(ValueError, match=r"[Cc]ompression ratio"):
            maybe_unzip(kmz)

    def test_rejects_too_many_files(self):
        """Archive with too many entries is rejected."""
        from treesight.constants import MAX_KMZ_FILE_COUNT

        buf = BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            for i in range(MAX_KMZ_FILE_COUNT + 1):
                zf.writestr(f"file_{i}.kml", b"<kml/>")
        with pytest.raises(ValueError, match=r"[Ff]ile count"):
            maybe_unzip(buf.getvalue())

    def test_rejects_nested_zip(self):
        """Archive containing another ZIP is not recursed into."""
        inner_kmz = _make_kmz(b"<kml/>", "doc.kml")
        outer = _make_kmz(inner_kmz, "doc.kml")
        # After extracting the outer ZIP, the content starts with PK magic.
        # maybe_unzip must not recurse — it returns the inner zip bytes.
        result = maybe_unzip(outer)
        assert result.startswith(b"PK")

    def test_accepts_normal_kmz(self, sample_kml_bytes: bytes):
        """A normal-sized KMZ passes all checks."""
        kmz = _make_kmz(sample_kml_bytes)
        result = maybe_unzip(kmz)
        assert result == sample_kml_bytes


# ---------------------------------------------------------------------------
# KML input validation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("encoding", ["utf-16", "utf-16-le", "utf-16-be"])
def test_rejects_utf16_doctype(encoding: str) -> None:
    from treesight.parsers import KmlDoctypeError, validate_kml_bytes

    kml = """<?xml version="1.0" encoding="UTF-16"?>
    <!DOCTYPE kml [<!ENTITY label "Benign plot">]>
    <kml xmlns="http://www.opengis.net/kml/2.2">
      <Document><name>&label;</name></Document>
    </kml>""".encode(encoding)

    with pytest.raises(KmlDoctypeError, match="DOCTYPE"):
        validate_kml_bytes(kml)


@pytest.mark.parametrize("encoding", ["utf-16", "utf-16-le", "utf-16-be"])
def test_accepts_valid_utf16_kml(encoding: str, sample_kml_bytes: bytes) -> None:
    from treesight.parsers import validate_kml_bytes

    kml = sample_kml_bytes.decode("utf-8").replace('encoding="UTF-8"', 'encoding="UTF-16"').encode(encoding)

    validate_kml_bytes(kml)
    assert len(parse_kml_lxml(kml, source_file="utf16.kml")) == 2


def test_rejects_utf16_external_doctype_without_loading_it() -> None:
    from treesight.parsers import KmlDoctypeError, validate_kml_bytes

    kml = """<?xml version="1.0" encoding="UTF-16"?>
    <!DOCTYPE kml SYSTEM "https://example.invalid/unused.dtd">
    <kml xmlns="http://www.opengis.net/kml/2.2"/>""".encode("utf-16")

    with pytest.raises(KmlDoctypeError, match="DOCTYPE"):
        validate_kml_bytes(kml)


class TestKmlInputValidation:
    """Tests for ``validate_kml_bytes`` — structural validation before parsing."""

    def test_rejects_malformed_xml(self, fixture_bytes):
        from treesight.parsers import validate_kml_bytes

        bad_xml = fixture_bytes("broken_truncated.kml")
        with pytest.raises(ValueError, match=r"[Mm]alformed|[Nn]ot well-formed|XML"):
            validate_kml_bytes(bad_xml)

    def test_rejects_missing_kml_namespace(self, fixture_bytes):
        from treesight.parsers import validate_kml_bytes

        no_ns = fixture_bytes("broken_missing_namespace.kml")
        with pytest.raises(ValueError, match=r"[Nn]amespace|KML"):
            validate_kml_bytes(no_ns)

    def test_rejects_non_xml_payload(self, fixture_bytes):
        from treesight.parsers import validate_kml_bytes

        payload = fixture_bytes("broken_not_xml.kml")
        with pytest.raises(ValueError, match=r"[Mm]alformed|XML"):
            validate_kml_bytes(payload)

    def test_rejects_dtd_declaration(self, fixture_bytes):
        from treesight.parsers import validate_kml_bytes

        with_dtd = fixture_bytes("broken_xxe_attempt.kml")
        with pytest.raises(ValueError, match=r"DOCTYPE|DTD|[Ee]ntit"):
            validate_kml_bytes(with_dtd)

    def test_rejects_padded_dtd_declaration(self):
        from treesight.parsers import validate_kml_bytes

        padded_dtd = (
            b"""<?xml version="1.0"?>
        <!-- """
            + (b"x" * 5000)
            + b""" -->
        <!DOCTYPE kml [<!ELEMENT kml ANY>]>
        <kml xmlns="http://www.opengis.net/kml/2.2">
          <Document><name>DTD should be rejected before parsing</name></Document>
        </kml>"""
        )

        with pytest.raises(ValueError, match=r"DOCTYPE|DTD|[Ee]ntit"):
            validate_kml_bytes(padded_dtd)

    def test_rejects_wrong_encoding_declaration(self, fixture_bytes):
        from treesight.parsers import validate_kml_bytes

        payload = fixture_bytes("broken_wrong_encoding.kml")
        with pytest.raises(ValueError, match=r"[Mm]alformed|[Ee]ncod|XML"):
            validate_kml_bytes(payload)

    def test_rejects_entity_expansion(self):
        """Billion-laughs-style entity expansion is rejected."""
        from treesight.parsers import validate_kml_bytes

        billion_laughs = b"""<?xml version="1.0"?>
        <!DOCTYPE lolz [
          <!ENTITY lol "lol">
          <!ENTITY lol2 "&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;">
        ]>
        <kml xmlns="http://www.opengis.net/kml/2.2">
          <Document><name>&lol2;</name></Document>
        </kml>"""
        with pytest.raises(ValueError, match=r"DOCTYPE|DTD|[Ee]ntit"):
            validate_kml_bytes(billion_laughs)

    def test_accepts_valid_kml(self, sample_kml_bytes: bytes):
        from treesight.parsers import validate_kml_bytes

        # Should not raise
        validate_kml_bytes(sample_kml_bytes)

    def test_accepts_google_extensions_namespace(self):
        from treesight.parsers import validate_kml_bytes

        kml = b"""<?xml version="1.0" encoding="UTF-8"?>
        <kml xmlns="http://www.opengis.net/kml/2.2"
             xmlns:gx="http://www.google.com/kml/ext/2.2">
          <Document><name>Test</name></Document>
        </kml>"""
        validate_kml_bytes(kml)

    def test_accepts_kml_22_namespace(self):
        from treesight.parsers import validate_kml_bytes

        kml = b"""<?xml version="1.0"?>
        <kml xmlns="http://www.opengis.net/kml/2.2">
          <Document><name>Test</name></Document>
        </kml>"""
        validate_kml_bytes(kml)


class TestCorpusFixtures:
    @pytest.mark.parametrize(
        "fixture_name",
        [
            "broken_no_placemarks.kml",
            "broken_points_only.kml",
            "broken_linestrings_only.kml",
        ],
    )
    def test_rejected_or_non_polygon_inputs_produce_no_features(self, fixture_name: str, fixture_bytes):
        features = parse_kml_lxml(fixture_bytes(fixture_name), source_file=fixture_name)
        assert len(features) == 0

    @pytest.mark.parametrize("fixture_name", ["broken_degenerate_coords.kml", "broken_out_of_range_coords.kml"])
    def test_invalid_polygon_inputs_are_rejected(self, fixture_name: str, fixture_bytes):
        with pytest.raises(ValueError):
            parse_kml_lxml(fixture_bytes(fixture_name), source_file=fixture_name)

    @pytest.mark.parametrize(
        ("fixture_name", "expected_count"),
        [
            ("real_google_earth_export.kml", 1),
            ("real_qgis_export.kml", 1),
            ("edge_antimeridian.kml", 2),
            ("edge_nested_folders.kml", 1),
            ("edge_mixed_geometries.kml", 1),
            ("edge_networklink.kml", 0),
            ("edge_multigeometry.kml", 1),
            ("edge_cdata_description.kml", 1),
            ("edge_empty_name.kml", 2),
        ],
    )
    def test_valid_tricky_fixture_feature_counts(self, fixture_name: str, expected_count: int, fixture_bytes):
        features = parse_kml_lxml(fixture_bytes(fixture_name), source_file=fixture_name)
        assert len(features) == expected_count
        if expected_count:
            assert all(len(feature.geometry.parts[0].outer) >= 4 for feature in features)

    def test_self_intersecting_polygon_is_rejected(self, fixture_bytes):
        with pytest.raises(ValueError, match="valid polygon"):
            parse_kml_lxml(fixture_bytes("edge_self_intersecting.kml"), source_file="edge_self_intersecting.kml")

    def test_xxe_fixture_rejected_before_network_attempt(self, fixture_bytes):
        with pytest.raises(ValueError, match=r"DOCTYPE|DTD|[Ee]ntit"):
            parse_kml_lxml(fixture_bytes("broken_xxe_attempt.kml"), source_file="broken_xxe_attempt.kml")


class TestFionaParserTimeout:
    """Fiona parser timeout and fallback behavior (\u00a77.1)."""

    def test_fiona_timeout_raises_timeout_error(self, sample_kml_bytes: bytes, monkeypatch):
        """parse_kml_fiona raises TimeoutError when GDAL hangs past the deadline."""
        import time

        import treesight.parsers.fiona_parser as fp_module

        def _slow_open(tmp_path: str, source_file: str) -> list:
            time.sleep(0.5)  # longer than 0.1s deadline; shorter than 5s (keeps tests fast)
            return []

        monkeypatch.setattr(fp_module, "_fiona_open_and_collect", _slow_open)
        monkeypatch.setattr(fp_module, "_FIONA_TIMEOUT_SECONDS", 0.1)

        with pytest.raises(TimeoutError, match="timed out"):
            fp_module.parse_kml_fiona(sample_kml_bytes)

    def test_ingestion_falls_back_to_lxml_on_fiona_timeout(self, sample_kml_bytes: bytes, monkeypatch):
        """When Fiona times out, parse_kml_from_blob falls back to lxml successfully."""
        import time
        from unittest.mock import MagicMock

        import treesight.parsers.fiona_parser as fp_module
        from treesight.models.blob_event import BlobEvent
        from treesight.pipeline.ingestion import parse_kml_from_blob

        def _slow_open(tmp_path: str, source_file: str) -> list:
            time.sleep(0.5)
            return []

        monkeypatch.setattr(fp_module, "_fiona_open_and_collect", _slow_open)
        monkeypatch.setattr(fp_module, "_FIONA_TIMEOUT_SECONDS", 0.1)

        storage = MagicMock()
        storage.download_bytes.return_value = sample_kml_bytes
        blob_event = BlobEvent(
            blob_url="https://teststorage.blob.core.windows.net/kml-input/analysis/test.kml",
            container_name="kml-input",
            blob_name="analysis/test.kml",
            content_length=len(sample_kml_bytes),
            content_type="application/vnd.google-earth.kml+xml",
            event_time="2025-01-15T10:30:00Z",
            correlation_id="test-123",
        )

        features = parse_kml_from_blob(blob_event, storage)
        assert len(features) >= 1  # lxml fallback parsed at least one feature


# ---------------------------------------------------------------------------
# Property-based tests (hypothesis)
# ---------------------------------------------------------------------------


class TestLxmlParserProperty:
    """Property-based fuzz tests for the lxml KML parser.

    Invariants checked:
    - Arbitrary byte inputs never cause unhandled/unexpected exceptions.
    - Well-formed KML with valid polygons always returns a list of Feature objects
      with consistent internal state (closed rings, correct indices, EPSG:4326 CRS).
    """

    @pytest.mark.parametrize("max_examples", [200])
    def test_arbitrary_bytes_no_unexpected_exception(self, max_examples):
        """Fuzz the parser with arbitrary bytes; only known exceptions may escape."""
        from hypothesis import given, settings
        from hypothesis import strategies as st
        from lxml.etree import XMLSyntaxError

        @given(payload=st.binary(min_size=0, max_size=4096))
        @settings(max_examples=max_examples)
        def _inner(payload: bytes) -> None:
            try:
                result = parse_kml_lxml(payload)
                assert isinstance(result, list)
                for f in result:
                    assert isinstance(f.name, str)
                    assert isinstance(f.geometry.parts[0].outer, tuple)
            except (ValueError, XMLSyntaxError):
                pass  # expected — malformed XML or validation error

        _inner()

    @pytest.mark.parametrize("max_examples", [200])
    def test_well_formed_kml_returns_valid_features(self, max_examples):
        """Generate minimal but structurally valid KML and verify feature invariants."""
        from hypothesis import assume, example, given, settings
        from hypothesis import strategies as st
        from shapely.geometry import MultiPoint, Polygon

        # Keep generated valid polygons within a hemisphere; dateline rejection
        # has its own deterministic regression.
        lon_st = st.floats(min_value=-90.0, max_value=90.0, allow_nan=False, allow_infinity=False)
        lat_st = st.floats(min_value=-90.0, max_value=90.0, allow_nan=False, allow_infinity=False)

        coord_st = st.tuples(lon_st, lat_st)

        # Build a 4-vertex polygon (will be auto-closed to 5 points)
        polygon_st = st.lists(coord_st, min_size=4, max_size=20)

        name_st = st.text(
            alphabet=st.characters(whitelist_categories=("Lu", "Ll", "Nd", "Zs")),
            min_size=1,
            max_size=80,
        )

        @example(
            name="tiny coordinates",
            coords=[
                (0.0, 0.0),
                (0.0, 1.0),
                (1.4090655822395929e-223, 0.0),
                (-1.0, 2.0986547999456177e-308),
            ],
        )
        @given(name=name_st, coords=polygon_st)
        @settings(max_examples=max_examples)
        def _inner(name: str, coords: list[tuple[float, float]]) -> None:
            # Require all coordinate components to be finite
            assume(all(abs(lon) <= 180 and abs(lat) <= 90 for lon, lat in coords))
            polygon = MultiPoint(coords).convex_hull
            assume(isinstance(polygon, Polygon) and polygon.area > 0)
            coords = list(polygon.exterior.coords)
            assume(_is_valid_serialized_polygon(coords))

            coord_str = " ".join(f"{lon},{lat},0" for lon, lat in coords)
            kml = (
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<kml xmlns="http://www.opengis.net/kml/2.2">'
                "<Document>"
                f"<Placemark><name>{name}</name>"
                "<Polygon><outerBoundaryIs><LinearRing>"
                f"<coordinates>{coord_str}</coordinates>"
                "</LinearRing></outerBoundaryIs></Polygon>"
                "</Placemark>"
                "</Document>"
                "</kml>"
            )
            features = parse_kml_lxml(kml.encode())
            # Must return a list (possibly empty if polygon is degenerate)
            assert isinstance(features, list)
            for f in features:
                # CRS must always be EPSG:4326
                assert f.crs == "EPSG:4326"
                # Exterior ring must be closed (first == last coord)
                ext = f.geometry.parts[0].outer
                assert len(ext) >= 3
                assert ext[0] == ext[-1], "Exterior ring must be closed"
                # feature_index must be a non-negative integer
                assert isinstance(f.feature_index, int)
                assert f.feature_index >= 0

        _inner()

    def test_tiny_convex_hull_is_rejected_by_serialized_validity_check(self):
        from shapely.geometry import MultiPoint

        points = [
            (0.0, 0.0),
            (0.0, 1.0),
            (1.4090655822395929e-223, 0.0),
            (-1.0, 2.0986547999456177e-308),
        ]
        hull = MultiPoint(points).convex_hull

        assert hull.area > 0
        assert not _is_valid_serialized_polygon(list(hull.exterior.coords))
