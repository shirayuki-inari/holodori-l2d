import json
import struct
from pathlib import Path

import pytest

from holodori_l2d.rebuild import rebuild


def test_rebuild_keeps_texture_bytes_and_expressions(tmp_path):
    model_dir = tmp_path / "live2d_mdl_04016-uniq-0079-00"
    model_dir.mkdir()
    (model_dir / "model.json").write_text(
        json.dumps({"m_Name": "04016_004", "_bytes": list(b"MOC3synthetic")}),
        encoding="utf-8",
    )
    (model_dir / "texture.png").write_bytes(b"synthetic PNG bytes")
    (model_dir / "physics.json").write_text(json.dumps({"_rig": {
        "Gravity": {"x": 4.371139e-8, "y": -1.0},
        "Wind": {"x": 0.0, "y": 0.0}, "Fps": 60, "SubRigs": [],
    }}), encoding="utf-8")
    expression_name = "live2d_exp_smile-01_04016_000"
    expression_dir = tmp_path / expression_name
    expression_dir.mkdir()
    (expression_dir / f"{expression_name}.json").write_text(
        json.dumps(
            {
                "Type": "Live2D Expression",
                "FadeInTime": 0.2,
                "FadeOutTime": 0.3,
                "Parameters": [{"Id": 'Param"4.371139e-08', "Value": -4.371139e-8, "Blend": 1}],
            }
        ),
        encoding="utf-8",
    )
    out = tmp_path / "out"
    result = rebuild(model_dir, out)
    model = json.loads(Path(result["model"]).read_text(encoding="utf-8"))
    ref = model["FileReferences"]["Textures"][0]
    assert ref == "04016_004.4096/texture.png"
    assert (out / ref).read_bytes() == b"synthetic PNG bytes"
    assert (out / "04016_004.moc3").read_bytes() == b"MOC3synthetic"
    physics = (out / model["FileReferences"]["Physics"]).read_text(encoding="utf-8")
    assert '"X": 0.00000004371139' in physics
    assert json.loads(physics)["Meta"]["EffectiveForces"]["Gravity"]["X"] == 4.371139e-8
    expression = (out / "expressions/smile-01.exp3.json").read_text(encoding="utf-8")
    assert '"Value": -0.00000004371139' in expression
    assert json.loads(expression)["Parameters"] == [
        {"Id": 'Param"4.371139e-08', "Value": -4.371139e-8, "Blend": "Add"}
    ]
    with pytest.raises(ValueError, match="--force"):
        (model_dir / "texture.png").write_bytes(b"changed")
        rebuild(model_dir, out)


def test_failed_forced_rebuild_does_not_replace_existing_files(tmp_path):
    model_dir = tmp_path / "live2d_mdl_04016-uniq-0079-00"
    model_dir.mkdir()
    source = model_dir / "model.json"
    texture = model_dir / "texture.png"
    texture.write_bytes(b"original texture")
    source.write_text(json.dumps({"m_Name": "model", "_bytes": list(b"MOC3original")}), encoding="utf-8")
    out = tmp_path / "output"
    rebuild(model_dir, out)
    original = {path.relative_to(out): path.read_bytes() for path in out.rglob("*") if path.is_file()}

    source.write_text(json.dumps({"m_Name": "model", "_bytes": list(b"MOC3new")}), encoding="utf-8")
    texture.unlink()
    with pytest.raises(ValueError, match="未找到纹理"):
        rebuild(model_dir, out, force=True)
    assert {path.relative_to(out): path.read_bytes() for path in out.rglob("*") if path.is_file()} == original

def test_physics_converts_forces_and_output_scales():
    from holodori_l2d.rebuild import _physics_json

    output = {
        "DestinationId": "ParamOut", "ParticleIndex": 1, "Weight": 50,
        "IsInverted": 1, "AngleScale": 2, "TranslationScale": {"x": 3, "y": 4},
    }
    rig = {
        "Gravity": {"x": 4.371139e-8, "y": -1.0}, "Wind": {"x": 0.25, "y": 0.0}, "Fps": 60,
        "SubRigs": [{
            "Name": "Hair", "Input": [],
            "Output": [{**output, "SourceComponent": component} for component in range(3)],
            "Particles": [{
                "InitialPosition": {"x": 1, "y": 2}, "Mobility": 0.5, "Delay": 0.2,
                "Acceleration": 1, "Radius": 4,
            }],
            "Normalization": {"Position": {"Minimum": -1, "Maximum": 1, "Default": 0}},
        }],
    }
    physics = _physics_json(rig)
    assert physics["Meta"]["EffectiveForces"] == {
        "Gravity": {"X": 4.371139e-8, "Y": -1.0}, "Wind": {"X": 0.25, "Y": 0.0},
    }
    assert physics["Meta"]["TotalOutputCount"] == 3
    assert physics["Meta"]["VertexCount"] == 1
    setting = physics["PhysicsSettings"][0]
    assert [(item["Type"], item["Scale"], item["Reflect"]) for item in setting["Output"]] == [
        ("X", 3, True), ("Y", 4, True), ("Angle", 2, True),
    ]
    assert setting["Vertices"][0]["Position"] == {"X": 1, "Y": 2}


@pytest.mark.parametrize("offset", [0, 5])
def test_streamed_curve_round_trips_to_bezier(tmp_path, monkeypatch, offset):
    import sys
    import zlib
    from types import SimpleNamespace

    from holodori_l2d.rebuild import _motion_json, _streamed_frames

    # v(t) = 2t³ - t² + 3t + 4, for t from 0 to 2.
    coefficients = (2.0, -1.0, 3.0, 4.0)
    packed = (struct.pack("<fiiffff", offset, 1, 0, *coefficients)
              + struct.pack("<fiiffff", offset + 2, 1, 0, 0, 0, 0, 22)
              + struct.pack("<fi", float("inf"), 0))
    words = list(struct.unpack(f"<{len(packed) // 4}I", packed))
    frames = _streamed_frames(words)
    assert [time for time, _keys in frames] == [offset, offset + 2]
    assert frames[0][1][0] == (4.0, coefficients)

    parameter = "Parameters/ParamAngleX"
    clip = {
        "m_Name": "synthetic", "m_SampleRate": 30,
        "m_ClipBindingConstant": {"genericBindings": [{"path": zlib.crc32(parameter.encode())}]},
        "m_MuscleClip": {
            "m_StartTime": offset, "m_StopTime": offset + 2, "m_LoopTime": 0,
            "m_Clip": {"data": {
                "m_StreamedClip": {"data": words, "curveCount": 1},
                "m_DenseClip": {"m_CurveCount": 0}, "m_ConstantClip": {"data": []},
            }},
        },
    }
    definition = {"baseAnimation": {"bindings": [{"path": parameter, "name": "ParamAngleX"}]}}
    objects = [
        SimpleNamespace(type=SimpleNamespace(name="AnimationClip"), read_typetree=lambda: clip),
        SimpleNamespace(type=SimpleNamespace(name="MonoBehaviour"), read_typetree=lambda: definition),
    ]
    config = SimpleNamespace(FALLBACK_UNITY_VERSION="installed")

    def load(_payload):
        assert config.FALLBACK_UNITY_VERSION == "synthetic target"
        return SimpleNamespace(objects=objects)

    monkeypatch.setitem(sys.modules, "UnityPy", SimpleNamespace(config=config, load=load))
    monkeypatch.setitem(sys.modules, "holodori_asset_tools.entrypoint.extract",
                        SimpleNamespace(UNITY_VERSION="synthetic target"))
    monkeypatch.setitem(sys.modules, "holodori_asset_tools", SimpleNamespace(
        crypto=SimpleNamespace(decrypt=lambda data, name: data)))
    bundle = tmp_path / "bundle"
    bundle.write_bytes(b"synthetic")
    name, motion = _motion_json(bundle)
    assert config.FALLBACK_UNITY_VERSION == "installed"
    assert name == "synthetic"
    assert motion["Meta"]["TotalSegmentCount"] == 1
    assert motion["Meta"]["TotalPointCount"] == 4
    curve, = motion["Curves"]
    assert curve["Id"] == "ParamAngleX"
    t0, v0, kind, t1, v1, t2, v2, t3, v3 = curve["Segments"]
    assert kind == 1

    def bezier(u, a, b, c, d):
        return (1 - u)**3 * a + 3 * (1 - u)**2 * u * b + 3 * (1 - u) * u**2 * c + u**3 * d

    for u in (0, 0.25, 0.5, 0.75, 1):
        t = 2 * u
        assert bezier(u, t0, t1, t2, t3) == pytest.approx(t, abs=1e-5)
        assert bezier(u, v0, v1, v2, v3) == pytest.approx(2*t**3 - t**2 + 3*t + 4, abs=1e-5)

    streamed = clip["m_MuscleClip"]["m_Clip"]["data"]["m_StreamedClip"]
    invalid = struct.pack("<fiiffff", offset, 1, -1, *coefficients)
    streamed["data"] = list(struct.unpack("<7I", invalid))
    with pytest.raises(ValueError, match="动作流曲线索引无效"):
        _motion_json(bundle)

    clip["m_ClipBindingConstant"]["genericBindings"] *= 2
    data = clip["m_MuscleClip"]["m_Clip"]["data"]
    data["m_StreamedClip"] = {"data": [], "curveCount": 0}
    dense = {"m_CurveCount": 1, "m_FrameCount": 2, "m_SampleRate": 1,
             "m_BeginTime": offset, "m_SampleArray": [1.0, 2.0]}
    data["m_DenseClip"] = dense
    data["m_ConstantClip"] = {"data": [3.0]}
    _, rebuilt = _motion_json(bundle)
    assert [curve["Segments"] for curve in rebuilt["Curves"]] == [
        [0, 1, 0, 1, 2], [0, 3, 0, 2, 3],
    ]
    for invalid in ({"m_SampleRate": 0}, {"m_SampleRate": float("nan")}, {"m_SampleArray": [1.0]}):
        data["m_DenseClip"] = {**dense, **invalid}
        with pytest.raises(ValueError, match="密集曲线采样无效"):
            _motion_json(bundle)


def test_duplicate_motion_names_get_distinct_files(monkeypatch):
    from holodori_l2d import rebuild as module

    monkeypatch.setattr(module, "_convert_motion", lambda bundle: ("live2d_mot_idle-01", {"bundle": bundle}))
    written = {}
    groups = module._write_motions(["first", "second"], written.__setitem__)
    files = [item["File"] for item in groups["Idle"]]
    assert files == ["motions/live2d_mot_idle-01.motion3.json", "motions/live2d_mot_idle-01-2.motion3.json"]
    assert [written[file]["bundle"] for file in files] == ["first", "second"]


@pytest.mark.parametrize("name", ["CON", "trailing."])
def test_motion_and_expression_names_must_be_portable(tmp_path, monkeypatch, name):
    from holodori_l2d import rebuild as module

    monkeypatch.setattr(module, "_convert_motion", lambda path: (name, {}))
    with pytest.raises(ValueError, match="无效或不安全"):
        module._write_motions(["motion"], lambda *args: pytest.fail("Unsafe motion should not be written"))

    folder = tmp_path / f"live2d_exp_{name}_00001_000"
    folder.mkdir()
    (folder / f"{folder.name}.json").write_text('{"Type": "Live2D Expression"}', encoding="utf-8")
    with pytest.raises(ValueError, match="无效或不安全"):
        module._write_expressions(tmp_path / "model", "00001",
                                  lambda *args: pytest.fail("Unsafe expression should not be written"))


def test_model_json_streams_only_top_level_fields(tmp_path):
    from holodori_l2d.rebuild import _read_model_json

    source = tmp_path / "model.json"
    payload = b"MOC3" + bytes(range(256)) * 512
    source.write_text(json.dumps({
        "extra": {"_bytes": list(b"MOC3ignored"), "m_Name": "nested", "_rig": "nested"},
        "_bytes": list(payload),
        "m_Name": "synthetic",
        "_rig": {"value": 0.25},
    }), encoding="utf-8")
    name, moc, rig = _read_model_json(source)
    assert name == "synthetic"
    assert isinstance(moc, bytearray) and moc == payload
    assert rig == {"value": 0.25}

    source.write_text('{"_bytes": [77, 79, 67, 51, 999]}', encoding="utf-8")
    with pytest.raises(ValueError, match="MOC3 数据包含无效字节"):
        _read_model_json(source)
    source.write_text('{"_bytes": [77, 79, 67, 51]', encoding="utf-8")
    with pytest.raises(ValueError, match="模型 JSON 格式无效"):
        _read_model_json(source)
