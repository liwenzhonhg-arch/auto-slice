"""Verify and re-key imported embeddings for the managed HTTP endpoint."""
import json
from pathlib import Path

import config
from cache_migration import embedding_contract, read
from flashrt_client import ResponseError, validate_vectors
from metrics import record
from state import digest_data, digest_file, write_json


def verified_embedding(work, rekey=True):
    work = Path(work)
    cache = work / "embeddings.json"
    body = work / "body_fixed.jsonl"
    if not cache.is_file() or not body.is_file():
        return False
    try:
        texts = [json.loads(line)["text"] for line in body.read_text(encoding="utf-8").splitlines() if line.strip()]
        if not texts:
            return False
        settings = {k: v for k, v in config.inference_identity().items() if k.startswith("embedding_")}
        contract = embedding_contract()
        expected = digest_data({"version": 3, "texts": texts, "settings": settings, "contract": contract})
        data = read(cache)
        validate_vectors(data.get("emb"), len(texts))
        if data.get("identity") == expected:
            return True
        manifest = work / "cache_import.json"
        if not manifest.is_file():
            return False
        imported = read(manifest)
        info = imported.get("embedding_rekey")
        if not info or digest_file(cache) != info.get("source_sha256"):
            return False
        old_settings = info["settings"]
        candidates = [digest_data({"version": 2, "texts": texts, "settings": old_settings})]
        if info.get("contract"):
            candidates.append(digest_data({"version": 3, "texts": texts, "settings": old_settings,
                                           "contract": info["contract"]}))
        if data.get("identity") not in candidates:
            return False
        if not rekey:
            return True
        write_json(cache, {"identity": expected, "emb": data["emb"]})
        record("embedding_rekey", source_sha256=info["source_sha256"], result_sha256=digest_file(cache))
        return True
    except (OSError, ValueError, KeyError, TypeError, ResponseError):
        return False
