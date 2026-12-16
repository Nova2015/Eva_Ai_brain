from pathlib import Path

import pytest

from src.engineering import freecad_adapter


@pytest.fixture(autouse=True)
def _isolated_engineering_output(tmp_path, monkeypatch):
    monkeypatch.setenv("EVA_ENGINEERING_OUTPUT_DIR", str(tmp_path / "engineering"))
    monkeypatch.setenv("EVA_DATA_GOVERNANCE_DB", str(tmp_path / "governance.db"))


def _build(operations, **kwargs):
    return freecad_adapter.build_freecad_macro(
        operations,
        owner_id="owner-1",
        workspace_id="cad",
        actor_id="owner-1",
        approved=True,
        **kwargs,
    )


def test_freecad_unit_aware_box_converts_cm_to_canonical_mm():
    manifest = _build(
        [{
            "op": "create_box",
            "name": "Box",
            "length": 10,
            "width": 5,
            "height": 0.25,
            "position": [1, 2, 0.5],
        }],
        input_unit="cm",
        display_unit="inch",
    )

    operation = manifest["operations"][0]
    assert operation["length_mm"] == 100.0
    assert operation["width_mm"] == 50.0
    assert operation["height_mm"] == 2.5
    assert operation["position_mm"] == [10.0, 20.0, 5.0]
    assert operation["display_values"] == {
        "length": pytest.approx(3.937007874015748),
        "width": pytest.approx(1.968503937007874),
        "height": pytest.approx(0.0984251968503937),
        "position": [
            pytest.approx(0.3937007874015748),
            pytest.approx(0.7874015748031497),
            pytest.approx(0.1968503937007874),
        ],
    }
    assert manifest["units"] == {
        "input_unit": "cm",
        "display_unit": "inch",
        "internal_unit": "mm",
        "step_export_unit": "mm",
    }
    macro = Path(manifest["macro_path"]).read_text(encoding="utf-8")
    assert "Part.makeBox(100.0, 50.0, 2.5" in macro
    assert "App.Vector(10.0, 20.0, 5.0)" in macro


def test_legacy_mm_fields_keep_mm_semantics_when_input_unit_is_cm():
    manifest = _build(
        [{
            "op": "create_box",
            "name": "LegacyBox",
            "length_mm": 10,
            "width_mm": 20,
            "height_mm": 3,
            "position_mm": [4, 5, 6],
        }],
        input_unit="cm",
    )

    operation = manifest["operations"][0]
    assert operation["length_mm"] == 10.0
    assert operation["width_mm"] == 20.0
    assert operation["height_mm"] == 3.0
    assert operation["position_mm"] == [4.0, 5.0, 6.0]


def test_freecad_unit_aware_cylinder_sphere_and_cone_convert_to_mm():
    manifest = _build(
        [
            {
                "op": "create_cylinder", "name": "Cylinder",
                "radius": 0.5, "height": 2, "position": [1, 0, 0],
            },
            {
                "op": "create_sphere", "name": "Sphere",
                "radius": 0.25, "center": [0, 1, 0],
            },
            {
                "op": "create_cone", "name": "Cone",
                "radius1": 1, "radius2": 0.2, "height": 3,
                "position": [0, 0, 1],
            },
        ],
        input_unit="cm",
    )

    cylinder, sphere, cone = manifest["operations"]
    assert (cylinder["radius_mm"], cylinder["height_mm"]) == (5.0, 20.0)
    assert cylinder["position_mm"] == [10.0, 0.0, 0.0]
    assert sphere["radius_mm"] == 2.5
    assert sphere["center_mm"] == [0.0, 10.0, 0.0]
    assert (cone["radius1_mm"], cone["radius2_mm"], cone["height_mm"]) == (10.0, 2.0, 30.0)
    assert cone["position_mm"] == [0.0, 0.0, 10.0]


def test_freecad_unit_aware_cone_preserves_default_zero_tip_radius():
    manifest = _build(
        [{"op": "create_cone", "name": "Cone", "radius1": 1, "height": 2}],
        input_unit="cm",
    )
    assert manifest["operations"][0]["radius2_mm"] == 0.0


@pytest.mark.parametrize(
    "operation",
    [
        {"op": "create_box", "name": "Box", "length": 1, "length_mm": 1,
         "width": 1, "height": 1},
        {"op": "create_box", "name": "Box", "length": 1, "width": 1,
         "height": 1, "position": [0, 0, 0], "position_mm": [0, 0, 0]},
    ],
)
def test_freecad_unit_aware_operations_reject_mixed_legacy_and_input_fields(operation):
    with pytest.raises(ValueError, match="either"):
        _build([operation], input_unit="cm")


@pytest.mark.parametrize("unit", ["yard", "", None, 12])
def test_freecad_macro_rejects_unsupported_input_units(unit):
    with pytest.raises(ValueError, match="unit"):
        _build(
            [{"op": "create_box", "name": "Box",
              "length": 1, "width": 1, "height": 1}],
            input_unit=unit,
        )


def test_freecad_macro_rejects_invalid_display_unit():
    with pytest.raises(ValueError, match="unit"):
        _build(
            [{"op": "create_box", "name": "Box",
              "length": 1, "width": 1, "height": 1}],
            input_unit="cm",
            display_unit="yard",
        )
