"""Import verified caches into a new job directory without changing the source."""
import ast
import json
import shutil
import wave
from pathlib import Path

import config
from flashrt_client import validate_vectors
from metrics import record
from state import digest_data, digest_file, write_json, write_text
from source_identity import normalize_sources
from subtitles import sentence_words

HERE = Path(__file__).resolve().parent
# SHA-256 of the exact source files at V2 commit 2472795.
V2_ASR_SOURCES = {"step1_asr.py": "eee305759ceaf2859e2d924f0cad6431c11fdc60ae2f5a3eacb19ca46b7ebedb",
                  "state.py": "a4823ce4681d38e10f38624a841c3867e9f9a3d1c19844dfcde5de5773405ad2"}
V3_PREVIOUS_ASR_SOURCES = {"step1_asr.py": "380cf7e958e9980166eaf790aa89c871e100454bae289f290dc5947d9af123de",
                           "state.py": V2_ASR_SOURCES["state.py"]}
V3_E16_ASR_SOURCES = {"step1_asr.py": "9e4394eb86cb8f44f7d0021cd3b1bec946e3e004d34c35e5060c8ad3fe92964d",
                      "state.py": V2_ASR_SOURCES["state.py"]}
V3_ASR_OPTIONS = {"asr_alignment_retries", "asr_allow_chunk_fallback", "asr_split_depth", "asr_split_min_seconds",
                  "asr_timing_policy"}
LEGACY = {
    "step1_asr.py": "2a76bc20dfa80bdb3ed0015e4f9a16863446fb5bfa19adc03a612fee224f4d87",
    "segmenter.py": "b5af3838b4ba04d9cb6915529bac72ec9ea531cd378d1201796ddf02c235e6cd",
    "flashrt_client.py": "e6e66b7b917f6e4beb4e373d9f94760cdc449f8088cfb59f1a58a4c3b5412d6f",
}


def read(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def symbols(filename, names):
    tree = ast.parse((HERE / filename).read_text(encoding="utf-8"))
    found = {}
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            found[node.name] = node
        elif isinstance(node, ast.ClassDef):
            for child in node.body:
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    found[node.name + "." + child.name] = child
    return digest_data({name: ast.dump(found[name], include_attributes=False) for name in names})


def embedding_contract():
    return digest_data({
        "segmenter": symbols("segmenter.py", ["embed"]),
        "client": symbols("flashrt_client.py", ["_json_object", "_multipart", "validate_vectors",
                    "FlashRTClient._request", "FlashRTClient._post", "FlashRTClient.embeddings"]),
        "format": 2,
    })


def scoped(settings, prefix):
    return {k: v for k, v in settings.items() if k.startswith(prefix + "_")}


def compatible_settings(old, new, role, trust_legacy=False):
    """Verify model identity and settings, with an explicit legacy launch exception."""
    if old == new:
        return True
    model, revision, endpoint, launch = (role + suffix for suffix in
                                        ("_model", "_bundle", "_base_url", "_launch_sha256"))
    if trust_legacy and launch not in old and new.get(launch) and old.get(model) and old.get(revision):
        new = {k: v for k, v in new.items() if k != launch}
    return (bool(old.get(model) and old.get(revision))
            and old.get(model) == new.get(model) and old.get(revision) == new.get(revision)
            and {k: v for k, v in old.items() if k != endpoint}
            == {k: v for k, v in new.items() if k != endpoint})


def verified_outputs(work, marker, names):
    p = work / marker
    if not p.is_file():
        return False
    outputs = read(p).get("outputs")
    return isinstance(outputs, dict) and all((work / name).is_file() and outputs.get(name) == digest_file(work / name)
                                              for name in names)


def restore_words(source, rows):
    """Rebuild word spans only if legacy chunks reproduce the verified sentences."""
    chunks = source / "asr_chunks"
    if not chunks.is_dir():
        return rows
    bounds = read(source / "segments.json")
    manifest = read(source / "asr_identity.json")
    rebuilt = []
    for i, (a, b) in enumerate(bounds):
        chunk = read(chunks / f"{i:06d}.json")
        if chunk.get("identity") != manifest or chunk.get("bounds") != [a, b]:
            return rows
        result = chunk["result"]
        segments = result["segments"]
        aligned = sentence_words(segments, result.get("words", []))
        for seg, words in zip(segments, aligned):
            row = {"id": len(rebuilt), "start": round(a+seg["start"], 3), "end": round(a+seg["end"], 3),
                   "text": seg["text"], "timing_source": result["timing_source"]}
            if words:
                row["words"] = [dict(w, start=round(a+w["start"], 3), end=round(a+w["end"], 3)) for w in words]
            rebuilt.append(row)
    if len(rows) != len(rebuilt) or any(any(a.get(k) != b.get(k) for k in ("id", "start", "end", "text", "timing_source"))
                                        for a, b in zip(rows, rebuilt)):
        return rows
    return rebuilt


def import_caches(source_out, work, identity, trust_legacy=False):
    source = Path(source_out).resolve() / "_中间文件"
    old = read(source / "job_state.json")["identity"]
    if old.get("video_sha256") != identity["video_sha256"]:
        raise ValueError("Cache source video hash differs")
    version = old.get("format")
    current = config.inference_identity()
    if version == 1:
        settings = old.get("inference", {})
        hashes = old.get("sources", {})
        asr_compatible = all(hashes.get(k) == LEGACY[k] for k in ("step1_asr.py", "flashrt_client.py"))
        emb_compatible = all(hashes.get(k) == LEGACY[k] for k in ("segmenter.py", "flashrt_client.py"))
    elif version == 2:
        settings = old.get("inference", {})
        old_stage = old.get("stages", {}).get("1", {})
        new_stage = identity["stages"]["1"]
        v2_import = (old_stage.get("sources") in (V2_ASR_SOURCES, V3_PREVIOUS_ASR_SOURCES, V3_E16_ASR_SOURCES)
                     and old_stage.get("client") == new_stage.get("client")
                     and old_stage.get("words") == new_stage.get("words")
                     and old_stage.get("settings") == scoped(settings, "asr"))
        old_implementation = {k: v for k, v in old_stage.items() if k != "settings"}
        new_implementation = {k: v for k, v in new_stage.items() if k != "settings"}
        if "sources" in old_implementation:
            old_implementation["sources"] = normalize_sources(old_implementation["sources"])
        same_implementation = old_implementation == new_implementation
        asr_compatible = (same_implementation and compatible_settings(old_stage.get("settings", {}),
                          new_stage.get("settings", {}), "asr", trust_legacy)) or v2_import
        emb_compatible = old.get("embedding_contract") in (identity["embedding_contract"],
            "49c008c423d240b22508ee3b3885a43d750ab8b8c8f865559109b7b417dca371")
    else:
        raise ValueError("Unsupported cache source format")
    v2_import = version == 2 and locals().get("v2_import", False) and old_stage != new_stage
    old_asr = (old.get("stages", {}).get("1", {}).get("settings", scoped(settings, "asr"))
               if version == 2 else scoped(settings, "asr"))
    new_asr = identity.get("stages", {}).get("1", {}).get("settings", scoped(current, "asr"))
    settings_match = (compatible_settings(old_asr, new_asr, "asr", trust_legacy) or
                      (v2_import and compatible_settings(old_asr, {k: v for k, v in new_asr.items()
                                                                  if k not in V3_ASR_OPTIONS}, "asr", trust_legacy)))
    if v2_import and new_asr.get("asr_timing_policy") == "strict":
        asr_compatible = False
    report = {}
    legacy_embedding_sha256 = None
    names = ("audio.wav", "segments.json", "sentences.jsonl")
    if not asr_compatible or not settings_match:
        report["asr"] = "重新运行，ASR 实现或模型配置不同"
    elif not verified_outputs(source, "stage_1.json", names):
        report["asr"] = "重新运行，阶段产物哈希不匹配或缺失"
    else:
        expected = digest_data({"video_sha256": identity["video_sha256"], "asr": old_asr, "format": 1})
        if read(source / "asr_identity.json") != expected:
            raise ValueError("ASR cache identity does not match source job")
        with wave.open(str(source / "audio.wav"), "rb") as wav:
            if (wav.getnchannels(), wav.getsampwidth(), wav.getframerate()) != (1, 2, 16000) or not wav.getnframes():
                raise ValueError("Invalid cached audio format")
            duration = wav.getnframes() / wav.getframerate()
        rows = [json.loads(line) for line in (source / "sentences.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
        if not rows or any(r.get("id") != i or not isinstance(r.get("text"), str) or not r["text"].strip()
                           or not 0 <= r["start"] < r["end"] <= duration + .01 for i, r in enumerate(rows)):
            raise ValueError("Invalid cached ASR sentences")
        if any(b["start"] < a["start"] for a, b in zip(rows, rows[1:])):
            raise ValueError("Cached ASR sentences are out of order")
        bounds = read(source / "segments.json")
        if not isinstance(bounds, list) or any(not 0 <= a < b <= duration + .01 for a, b in bounds):
            raise ValueError("Invalid cached ASR segment bounds")
        if version == 1:
            try:
                rows = restore_words(source, rows)
            except (OSError, ValueError, KeyError, TypeError):
                pass
        work.mkdir(parents=True, exist_ok=True)
        for name in ("audio.wav", "segments.json"):
            shutil.copy2(source / name, work / name)
        write_json(work / "asr_identity.json", digest_data({"video_sha256": identity["video_sha256"], "asr": new_asr, "format": 1}))
        if v2_import:
            # Historical files do not prove that timestamps were not patched on K3.
            for row in rows:
                row["timing_precision"] = "unknown_legacy"
                row.pop("words", None)
        write_text(work / "sentences.jsonl", "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows))
        write_json(work / "stage_1.json", {"outputs": {n: digest_file(work / n) for n in names}})
        report["asr"] = "已校验并复用；历史时间戳精度未知" if v2_import else "已校验并复用"
    embedding_marker = next((m for m in ("stage_4_plan.json", "stage_4.json")
                             if verified_outputs(source, m, ("embeddings.json",))), None)
    old_embedding = (old.get("stages", {}).get("4", {}).get("settings", scoped(settings, "embedding"))
                     if version == 2 else scoped(settings, "embedding"))
    new_embedding = identity.get("stages", {}).get("4", {}).get("settings", scoped(current, "embedding"))
    embedding_rekey = None
    if not emb_compatible or not compatible_settings(old_embedding, new_embedding, "embedding", trust_legacy):
        report["embedding"] = "重新运行，向量实现或模型配置不同"
    elif not embedding_marker:
        report["embedding"] = "重新运行，缺少通过哈希验证的向量缓存"
    else:
        data = read(source / "embeddings.json")
        vectors = data.get("emb")
        if not isinstance(data.get("identity"), str) or not isinstance(vectors, list) or not vectors:
            raise ValueError("Invalid cached embeddings")
        validate_vectors(vectors, len(vectors))
        work.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source / "embeddings.json", work / "embeddings.json")
        if version == 1 or old.get("embedding_contract") != identity.get("embedding_contract") or old_embedding != new_embedding:
            legacy_embedding_sha256 = digest_file(work / "embeddings.json")
            embedding_rekey = {"settings": old_embedding, "contract": old.get("embedding_contract"),
                               "source_sha256": legacy_embedding_sha256}
        report["embedding"] = "已导入，分章时继续核对纠错文本和模型身份"
    work.mkdir(parents=True, exist_ok=True)
    write_json(work / "cache_import.json", {"source_identity_sha256": digest_data(old), "results": report,
                                           "legacy_embedding_sha256": legacy_embedding_sha256,
                                           "embedding_rekey": embedding_rekey,
                                           "legacy_runtime_config_confirmed": trust_legacy})
    for kind, reason in report.items():
        record("cache_import", cache=kind, reason=reason)
        print(f"缓存 {kind}：{reason}", flush=True)
    return report
