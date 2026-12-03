"""Rebuild a Cubism preview package from holodori-asset-tools' extracted files.

MOC3 and textures are copied; physics and expressions are converted to Cubism
JSON. Unity AnimationClips are reconstructed as approximate motion3.json files.
"""

from __future__ import annotations

import argparse
import functools
import json
import math
import re
import struct
import tempfile
import warnings
import zlib
from collections import deque
from decimal import Decimal
from itertools import islice, pairwise
from pathlib import Path

import ijson
from ijson.common import ObjectBuilder

from .assets import unity_loading
from .naming import validate_name
from .publication import check_output_folder, publish_files
from .util import filename_key, filesystem_path, is_link, path_lock, use_utf8_stdio, write_checked


BLENDS = {0: "Overwrite", 1: "Add", 2: "Multiply"}
COMPONENTS = {0: "X", 1: "Y", 2: "Angle"}
GROUPS = {"EyeBlink": ("ParamEyeLOpen", "ParamEyeROpen"), "LipSync": ("ParamMouthOpenY",)}
JSON_EXPONENT = re.compile(r'"(?:[^"\\]|\\.)*"|(-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?[eE][+-]?[0-9]+)')


def _cubism_json_bytes(value: object) -> bytes:
    """Emit plain decimal numbers for Cubism's native JSON reader."""
    text = json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False)
    # Match complete strings so exponent-like text inside them is preserved.
    text = JSON_EXPONENT.sub(
        lambda token: format(Decimal(token[1]), "f") if token[1] is not None else token[0], text
    )
    return (text + "\n").encode("utf-8")


def _vector(value: dict[str, float]) -> dict[str, float]:
    return {"X": value["x"], "Y": value["y"]}


def _output_scale(item: dict) -> float:
    component = COMPONENTS[item["SourceComponent"]]
    return item["AngleScale"] if component == "Angle" else item["TranslationScale"][component.lower()]


def _physics_json(rig: dict) -> dict:
    subrigs = rig["SubRigs"]
    settings = []
    dictionary = []
    for index, subrig in enumerate(subrigs, 1):
        setting_id = f"PhysicsSetting{index}"
        name = subrig.get("Name") or setting_id
        if "\ufffd" in name:
            name = setting_id  # UnityPy could not decode the original label.
        dictionary.append({"Id": setting_id, "Name": name})
        inputs = [
            {
                "Source": {"Target": "Parameter", "Id": item["SourceId"]},
                "Weight": item["Weight"],
                "Type": COMPONENTS[item["SourceComponent"]],
                "Reflect": bool(item["IsInverted"]),
            }
            for item in subrig["Input"]
        ]
        outputs = [
            {
                "Destination": {"Target": "Parameter", "Id": item["DestinationId"]},
                "VertexIndex": item["ParticleIndex"],
                "Scale": _output_scale(item),
                "Weight": item["Weight"],
                "Type": COMPONENTS[item["SourceComponent"]],
                "Reflect": bool(item["IsInverted"]),
            }
            for item in subrig["Output"]
        ]
        vertices = [
            {
                "Position": _vector(item["InitialPosition"]),
                "Mobility": item["Mobility"],
                "Delay": item["Delay"],
                "Acceleration": item["Acceleration"],
                "Radius": item["Radius"],
            }
            for item in subrig["Particles"]
        ]
        settings.append(
            {
                "Id": setting_id,
                "Input": inputs,
                "Output": outputs,
                "Vertices": vertices,
                "Normalization": subrig["Normalization"],
            }
        )
    return {
        "Version": 3,
        "Meta": {
            "PhysicsSettingCount": len(subrigs),
            "TotalInputCount": sum(len(x["Input"]) for x in subrigs),
            "TotalOutputCount": sum(len(x["Output"]) for x in subrigs),
            "VertexCount": sum(len(x["Particles"]) for x in subrigs),
            "EffectiveForces": {
                "Gravity": _vector(rig["Gravity"]),
                "Wind": _vector(rig["Wind"]),
            },
            "PhysicsDictionary": dictionary,
            "Fps": rig["Fps"],
        },
        "PhysicsSettings": settings,
    }


def _streamed_frames(words: list[int]) -> list[tuple[float, dict[int, tuple[float, tuple[float, ...]]]]]:
    """Read Unity's streamed keyframes from their little-endian uint32 words."""
    try:
        raw = struct.pack(f"<{len(words)}I", *words)
    except struct.error as error:
        raise ValueError("动作流数据应为无符号 32 位整数") from error
    position = 0
    frames = []
    while position < len(raw):
        if len(raw) - position < 8:
            raise ValueError("动作流关键帧头不完整")
        time, count = struct.unpack_from("<fi", raw, position)
        position += 8
        if not 0 <= count <= (len(raw) - position) // 20:
            raise ValueError("动作流关键帧数量无效")
        keys = {}
        for _ in range(count):
            index, *coefficients = struct.unpack_from("<iffff", raw, position)
            position += 20
            keys[index] = (coefficients[3], tuple(coefficients))
        if math.isfinite(time):  # Unity adds -FLT_MAX and +INF sentinels.
            frames.append((time, keys))
    return frames


def _motion_json(bundle_path: Path) -> tuple[str, dict]:
    """Convert a Unity Cubism AnimationClip's parameter curves to motion3.json."""
    from holodori_asset_tools import crypto

    payload = crypto.decrypt(bundle_path.read_bytes(), bundle_path.name)
    with unity_loading() as UnityPy:
        from holodori_asset_tools.entrypoint.extract import UNITY_VERSION

        UnityPy.config.FALLBACK_UNITY_VERSION = UNITY_VERSION
        warnings.simplefilter("ignore")
        env = UnityPy.load(payload)
        clip = next((obj.read_typetree() for obj in env.objects if obj.type.name == "AnimationClip"), None)
        define = next(
            (
                data
                for obj in env.objects
                if obj.type.name == "MonoBehaviour"
                if (data := obj.read_typetree()).get("baseAnimation", {}).get("bindings")
            ),
            None,
        )
    if clip is None or define is None:
        raise ValueError(f"动作包缺少 AnimationClip 或参数映射：{bundle_path}")
    path_to_name = {
        zlib.crc32(binding["path"].encode("utf-8")): binding["name"]
        for binding in define["baseAnimation"]["bindings"]
        if binding["path"].startswith("Parameters/")
    }
    bindings = clip["m_ClipBindingConstant"]["genericBindings"]
    muscle = clip["m_MuscleClip"]
    data = muscle["m_Clip"]["data"]
    streamed = data["m_StreamedClip"]
    dense = data["m_DenseClip"]
    constants = data["m_ConstantClip"]["data"]
    start_time = muscle["m_StartTime"]
    duration = muscle["m_StopTime"] - start_time
    if not math.isfinite(duration) or duration <= 0:
        raise ValueError(f"动作时长无效：{bundle_path}")
    fps = clip["m_SampleRate"]
    if not math.isfinite(fps) or fps <= 0:
        raise ValueError(f"动作帧率无效：{bundle_path}")
    keys_by_index: dict[int, list[tuple[float, float, tuple[float, ...] | None]]] = {}
    for time, frame_keys in _streamed_frames(streamed["data"]):
        for index, (value, coefficients) in frame_keys.items():
            if not 0 <= index < streamed["curveCount"]:
                raise ValueError(f"动作流曲线索引无效：{index}")
            keys_by_index.setdefault(index, []).append((time - start_time, value, coefficients))

    # Unity stores dense curves as consecutive samples, and constants after
    # streamed+dense binding indices. Most Holodori clips use all three kinds.
    dense_count = dense["m_CurveCount"]
    frames = dense.get("m_FrameCount", 0)
    rate = dense.get("m_SampleRate", 0)
    begin = dense.get("m_BeginTime", 0)
    sample_array = dense.get("m_SampleArray", [])
    if (not 0 <= dense_count <= len(bindings) or frames < 0
            or (dense_count and (not frames or not math.isfinite(rate) or rate <= 0
                                 or not math.isfinite(begin) or len(sample_array) < frames * dense_count))):
        raise ValueError(f"动作密集曲线采样无效：{bundle_path}")
    for index in range(dense_count):
        samples: list[tuple[float, float, tuple[float, ...] | None]] = [
            (begin - start_time + frame / rate, sample_array[frame * dense_count + index], None)
            for frame in range(frames)
        ]
        if not all(math.isfinite(time) and math.isfinite(value) for time, value, _ in samples):
            raise ValueError(f"动作密集曲线包含非有限值：{bundle_path}")
        keys_by_index[streamed["curveCount"] + index] = samples
    for index, value in enumerate(constants):
        keys_by_index[streamed["curveCount"] + dense_count + index] = [
            (0.0, value, None),
            (duration, value, None),
        ]

    curves = []
    segment_count = 0
    point_count = 0
    for index, keyframes in sorted(keys_by_index.items()):
        if not 0 <= index < len(bindings):
            raise ValueError(f"动作曲线索引超出绑定表：{index}")
        name = path_to_name.get(bindings[index]["path"])
        if name is None:
            raise ValueError(f"找不到动作参数名：{bundle_path.name} / {index}")
        keys = sorted((k for k in keyframes if 0 <= k[0] <= duration + 0.001), key=lambda k: k[0])
        if not keys:
            continue
        if not all(math.isfinite(value) for _, value, _ in keys):
            raise ValueError(f"动作曲线包含非有限值：{bundle_path}")
        segments: list[float | int] = [keys[0][0], keys[0][1]]
        point_count += 1
        for left, right in pairwise(keys):
            t0, v0, coeff = left
            t1, v1, _ = right
            dt = t1 - t0
            if dt <= 0:
                continue
            if coeff is None or (coeff[0] == coeff[1] == coeff[2] == 0):
                kind = 0 if coeff is None or v0 == v1 else 2
                segments.extend((kind, t1, v1))
                point_count += 1
            else:
                tangent = coeff[2] * dt
                control1 = v0 + tangent / 3
                control2 = v0 + (2 * tangent + coeff[1] * dt * dt) / 3
                if not all(math.isfinite(x) for x in (control1, control2)):
                    segments.extend((0, t1, v1))
                    point_count += 1
                else:
                    segments.extend(
                        (1, t0 + dt / 3, control1, t1 - dt / 3, control2, t1, v1)
                    )
                    point_count += 3
            segment_count += 1
        segments = [round(value, 5) if isinstance(value, float) else value for value in segments]
        curves.append({"Target": "Parameter", "Id": name, "Segments": segments})
    if not curves:
        raise ValueError(f"动作包没有可转换的参数曲线：{bundle_path}")
    motion = {
        "Version": 3,
        "Meta": {
            "Duration": duration,
            "Fps": fps,
            "Loop": bool(muscle["m_LoopTime"]),
            "AreBeziersRestricted": True,
            "CurveCount": len(curves),
            "TotalSegmentCount": segment_count,
            "TotalPointCount": point_count,
            "UserDataCount": 0,
            "TotalUserDataSize": 0,
        },
        "Curves": curves,
    }
    return clip["m_Name"], motion


@functools.lru_cache(maxsize=128)
def _cached_motion(path: Path, mtime_ns: int, size: int) -> tuple[str, dict]:
    return _motion_json(path)


def _convert_motion(bundle: Path) -> tuple[str, dict]:
    """Convert each shared motion bundle once per process, e.g. across a character pack."""
    stat = bundle.stat()
    return _cached_motion(bundle.resolve(), stat.st_mtime_ns, stat.st_size)


def _write_expressions(model_dir: Path, char_id: str, write_json) -> tuple[list[dict], set[str]]:
    """Convert this character's extracted expressions; return references and parameter IDs."""
    expressions = []
    parameter_ids: set[str] = set()
    for folder in sorted(model_dir.parent.glob(f"live2d_exp_*_{char_id}_000")):
        source = folder / f"{folder.name}.json"
        if is_link(folder) or is_link(source):
            raise ValueError(f"表情来源不是普通文件：{source}")
        if not source.is_file():
            continue
        data = json.loads(source.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError(f"表情 JSON 格式无效：{source.name}")
        if data.get("Type") != "Live2D Expression":
            continue
        label = folder.name.removeprefix("live2d_exp_").removesuffix(f"_{char_id}_000")
        validate_name(label)
        params = [{"Id": x["Id"], "Value": x["Value"], "Blend": BLENDS[x["Blend"]]} for x in data["Parameters"]]
        parameter_ids.update(x["Id"] for x in params)
        file = f"expressions/{label}.exp3.json"
        write_json(file, {
            "Type": "Live2D Expression", "FadeInTime": data["FadeInTime"],
            "FadeOutTime": data["FadeOutTime"], "Parameters": params,
        })
        expressions.append({"Name": label, "File": file})
    return expressions, parameter_ids


def _write_motions(bundles, write_json) -> dict[str, list[dict]]:
    """Convert motion bundles, grouped as Idle or by their motion-name prefix."""
    motions: dict[str, list[dict]] = {}
    used_names = set()
    for bundle in bundles:
        name, motion = _convert_motion(bundle)
        if not re.fullmatch(r"[\w.-]+", name):
            raise ValueError(f"不安全的动作文件名：{name!r}")
        validate_name(name)
        stem = name
        suffix = 2
        while filename_key(stem) in used_names:
            stem = f"{name}-{suffix}"
            suffix += 1
        used_names.add(filename_key(stem))
        file = f"motions/{stem}.motion3.json"
        write_json(file, motion)
        group = "Idle" if "_idle-" in name else name.removeprefix("live2d_mot_").split("-", 1)[0].capitalize()
        motions.setdefault(group, []).append({"File": file, "FadeInTime": 0.5, "FadeOutTime": 0.5})
    return motions


def _value_events(opening, events):
    """Consume the remaining events of an array or object."""
    if opening not in ("start_map", "start_array"):
        return
    depth = 1
    for event, value in events:
        yield event, value
        if event in ("start_map", "start_array"):
            depth += 1
        elif event in ("end_map", "end_array"):
            depth -= 1
            if depth == 0:
                return


def _moc_bytes(events) -> bytearray | None:
    magic = list(islice(events, 4))
    if magic != [("number", byte) for byte in b"MOC3"]:
        return None
    moc = bytearray(b"MOC3")
    for event, value in events:
        if event == "end_array":
            return moc
        if event != "number" or not isinstance(value, int) or not 0 <= value <= 255:
            raise ValueError("MOC3 数据包含无效字节")
        moc.append(value)
    raise ValueError("MOC3 数据不完整")


def _read_model_json(path: Path) -> tuple[str | None, bytearray | None, dict | None]:
    """Read only the top-level model fields and avoid building a list of MOC3 bytes."""
    name = moc = rig = None
    try:
        with path.open("rb") as source:
            events = iter(ijson.basic_parse(source))
            if next(events)[0] == "start_map":
                for event, key in events:
                    if event == "end_map":
                        break
                    first = next(events)
                    value = _value_events(first[0], events)
                    if key == "m_Name" and first[0] == "string":
                        name = first[1]
                    elif key == "_bytes" and first[0] == "start_array":
                        if (payload := _moc_bytes(value)) is not None:
                            if moc is not None:
                                raise ValueError("模型包内发现多个 MOC3，无法自动选择")
                            moc = payload
                    elif key == "_rig":
                        if first[0] != "start_map" or rig is not None:
                            raise ValueError(f"模型物理配置无效或重复：{path.name}")
                        builder = ObjectBuilder()
                        builder.event(*first)
                        for item_event, item in value:
                            builder.event(item_event, float(item) if isinstance(item, Decimal) else item)
                        rig = builder.value
                    deque(value, maxlen=0)
            deque(events, maxlen=0)  # Also check the rest of the document for malformed JSON.
    except (ijson.JSONError, StopIteration) as error:
        raise ValueError(f"模型 JSON 格式无效：{path.name}") from error
    return name, moc, rig


def build_model(
    model_dir: Path,
    output_dir: Path,
    *,
    motion_bundles: list[Path] | None = None,
    motion_directory: Path | None = None,
    motion_pattern: str = "live2d_mot_*",
    model_name: str | None = None,
) -> dict:
    model_dir = filesystem_path(model_dir)
    result_dir = output_dir
    output_dir = filesystem_path(output_dir)
    if is_link(model_dir) or not model_dir.is_dir():
        raise ValueError(f"找不到已提取的模型目录：{model_dir}")
    match = re.fullmatch(r"live2d_mdl_(\d{5})-.+", model_dir.name)
    if not match:
        raise ValueError("模型目录名应为 live2d_mdl_<角色编号>-... 格式")
    char_id = match.group(1)
    files: list[str] = []

    def write(relative: str, data: bytes | bytearray) -> None:
        write_checked(output_dir / relative, data, force=False)
        files.append(relative)

    def write_json(relative: str, value: object) -> None:
        write(relative, _cubism_json_bytes(value))

    moc = None
    rig = None
    for path in sorted(model_dir.glob("*.json")):
        if is_link(path):
            raise ValueError(f"模型来源不是普通文件：{path}")
        name, model_bytes, physics = _read_model_json(path)
        if model_bytes is not None:
            if moc is not None:
                raise ValueError("模型包内发现多个 MOC3，无法自动选择")
            moc = model_bytes
            if model_name is None:
                model_name = name
        if physics is not None:
            if rig is not None:
                raise ValueError("模型包内发现多个物理配置，无法自动选择")
            rig = physics
    if moc is None:
        raise ValueError("模型包内未找到 MOC3 数据")
    if model_name is None:
        raise ValueError("模型包中的 MOC3 缺少文件名")
    validate_name(model_name)
    moc_name = model_name + ".moc3"
    write(moc_name, moc)

    textures = sorted(model_dir.glob("*.png"))
    if not textures:
        raise ValueError("模型包内未找到纹理 PNG")
    texture_folder = model_name + ".4096"
    for source in textures:
        if is_link(source):
            raise ValueError(f"纹理来源不是普通文件：{source}")
        write(f"{texture_folder}/{source.name}", source.read_bytes())

    references: dict[str, object] = {
        "Moc": moc_name,
        "Textures": [f"{texture_folder}/{path.name}" for path in textures],
    }
    if rig is not None:
        physics_name = model_name + ".physics3.json"
        write_json(physics_name, _physics_json(rig))
        references["Physics"] = physics_name

    expressions, expression_ids = _write_expressions(model_dir, char_id, write_json)
    if expressions:
        references["Expressions"] = expressions
    sources = list(map(filesystem_path, motion_bundles or []))
    if motion_directory is not None:
        sources.extend(sorted(filesystem_path(motion_directory).glob(motion_pattern)))
    motions = _write_motions(dict.fromkeys(sources), write_json)
    if motions:
        references["Motions"] = motions

    groups = [
        {"Target": "Parameter", "Name": name, "Ids": ids}
        for name, candidates in GROUPS.items()
        if (ids := [x for x in candidates if x in expression_ids])
    ]
    model_json = {"Version": 3, "FileReferences": references, "Groups": groups, "HitAreas": []}
    write_json(model_name + ".model3.json", model_json)
    return {
        "model": str(result_dir / (model_name + ".model3.json")),
        "textures": len(textures),
        "physics_groups": len(rig["SubRigs"]) if rig is not None else 0,
        "expressions": len(expressions),
        "motions": sum(map(len, motions.values())),
        "files": files,
    }


def rebuild(
    model_dir: Path,
    output_dir: Path,
    *,
    motion_bundles: list[Path] | None = None,
    motion_directory: Path | None = None,
    motion_pattern: str = "live2d_mot_*",
    force: bool = False,
    model_name: str | None = None,
) -> dict:
    native_output = filesystem_path(output_dir)
    if is_link(native_output):
        raise ValueError(f"输出路径不是普通目录：{output_dir}")
    destination = native_output.resolve()
    check_output_folder(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".holodori-rebuild-", dir=destination.parent) as temporary:
        staged = Path(temporary) / "model"
        summary = build_model(model_dir, staged, motion_bundles=motion_bundles,
                              motion_directory=motion_directory, motion_pattern=motion_pattern, model_name=model_name)
        with path_lock(destination, timeout=0):
            publish_files(staged, destination, summary["files"], force=force)
    summary["model"] = str(output_dir / Path(summary["model"]).name)
    return summary


def main() -> None:
    use_utf8_stdio()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("model_dir", type=Path, help="holodori extract 生成的 live2d_mdl_* 目录")
    parser.add_argument("-o", "--output-dir", type=Path, required=True)
    parser.add_argument(
        "--motion-bundle", type=Path, action="append", default=[],
        help="实验性：原始 live2d_mot_* Unity 包，转换为近似动作；可重复指定",
    )
    parser.add_argument("--motion-dir", type=Path, help="实验性：包含原始 live2d_mot_* Unity 包的目录")
    parser.add_argument(
        "--motion-pattern", default="live2d_mot_*",
        help="--motion-dir 下要转换的文件名模式；例如 live2d_mot_*_lv05*",
    )
    parser.add_argument("--force", action="store_true", help="覆盖输出目录中同名文件")
    args = parser.parse_args()
    try:
        summary = rebuild(
            args.model_dir,
            args.output_dir,
            motion_bundles=args.motion_bundle,
            motion_directory=args.motion_dir,
            motion_pattern=args.motion_pattern,
            force=args.force,
        )
    except KeyboardInterrupt:
        parser.exit(130, "已取消。\n")
    except ModuleNotFoundError as error:
        if error.name not in {"holodori_asset_tools", "UnityPy", "cricodecs", "fmod_toolkit", "pyfmodex"}:
            raise
        parser.exit(1, f"缺少资源依赖 {error.name}，请按 README 的安装命令安装 [assets]。\n")
    except (ValueError, RuntimeError, OSError, KeyError, IndexError, TypeError, ArithmeticError) as error:
        parser.exit(1, f"错误：{error}\n")
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
