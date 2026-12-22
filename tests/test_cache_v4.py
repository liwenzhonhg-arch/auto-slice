"""Check V3 cache import across the managed endpoint boundary."""
import json
import sys
import tempfile
import unittest
import wave
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "code"))
import config
import run
import cache_migration
import cache_v4
from state import digest_data, digest_file, write_json


class ManagedCacheTest(unittest.TestCase):
    def test_endpoint_change_requires_same_model_and_revision(self):
        old = {"asr_model": "model", "asr_bundle": "v1", "asr_base_url": "http://old"}
        self.assertTrue(cache_migration.compatible_settings(old, dict(old, asr_base_url="http://new"), "asr"))
        self.assertFalse(cache_migration.compatible_settings(old, dict(old, asr_base_url="http://new",
                                                                      asr_bundle="v2"), "asr"))
        self.assertFalse(cache_migration.compatible_settings(dict(old, asr_bundle=""),
            dict(old, asr_bundle="", asr_base_url="http://new"), "asr"))
        managed = dict(old, asr_launch_sha256="a" * 64)
        self.assertFalse(cache_migration.compatible_settings(old, managed, "asr"))
        self.assertTrue(cache_migration.compatible_settings(old, managed, "asr", trust_legacy=True))
        self.assertFalse(cache_migration.compatible_settings(managed,
            dict(managed, asr_launch_sha256="b" * 64), "asr", trust_legacy=True))

    def test_import_and_rekey_only_verified_texts(self):
        original = {"asr_model": "asr", "asr_bundle": "a1", "asr_base_url": "http://old-asr",
                    "embedding_model": "embed", "embedding_bundle": "e1", "embedding_base_url": "http://old-emb"}
        with tempfile.TemporaryDirectory(prefix="autoslice-cache-test-") as tmp, patch.dict(config._cfg, original):
            root = Path(tmp)
            media = root / "media.bin"
            media.write_bytes(b"source")
            src = root / "old" / "_中间文件"
            src.mkdir(parents=True)
            identity = run.identity(media, [120, 210])
            write_json(src / "job_state.json", {"identity": identity})
            with wave.open(str(src / "audio.wav"), "wb") as f:
                f.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
                f.writeframes(b"\0\0" * 16000)
            write_json(src / "segments.json", [[0, 1]])
            (src / "sentences.jsonl").write_text(json.dumps({"id": 0, "start": 0, "end": 1, "text": "测试"}),
                                                   encoding="utf-8")
            old_asr = cache_migration.scoped(identity["inference"], "asr")
            write_json(src / "asr_identity.json", digest_data({"video_sha256": identity["video_sha256"],
                       "asr": old_asr, "format": 1}))
            write_json(src / "stage_1.json", {"outputs": {n: digest_file(src / n) for n in
                       ("audio.wav", "segments.json", "sentences.jsonl")}})
            old_emb = cache_migration.scoped(identity["inference"], "embedding")
            key = digest_data({"version": 3, "texts": ["测试"], "settings": old_emb,
                               "contract": identity["embedding_contract"]})
            write_json(src / "embeddings.json", {"identity": key, "emb": [[1.0, 2.0]]})
            write_json(src / "stage_4_plan.json", {"outputs": {"embeddings.json": digest_file(src / "embeddings.json")}})
            source_hash = digest_file(src / "embeddings.json")
            with patch.dict(config._cfg, {"asr_base_url": "http://new-asr", "embedding_base_url": "http://new-emb"}):
                new_id = run.identity(media, [120, 210])
                dest = root / "new" / "_中间文件"
                report = cache_migration.import_caches(root / "old", dest, new_id)
                self.assertIn("复用", report["asr"])
                (dest / "body_fixed.jsonl").write_text(json.dumps({"text": "错误"}), encoding="utf-8")
                self.assertFalse(cache_v4.verified_embedding(dest))
                (dest / "body_fixed.jsonl").write_text(json.dumps({"text": "测试"}), encoding="utf-8")
                self.assertTrue(cache_v4.verified_embedding(dest))
                self.assertEqual(json.loads((dest / "embeddings.json").read_text())["emb"], [[1.0, 2.0]])
                self.assertEqual(digest_file(src / "embeddings.json"), source_hash)
                with patch.dict(config._cfg, {"asr_bundle": "a2", "embedding_bundle": "e2"}):
                    changed = cache_migration.import_caches(root / "old", root / "different", run.identity(media, [120, 210]))
                    self.assertIn("重新运行", changed["asr"])
                    self.assertIn("重新运行", changed["embedding"])


if __name__ == "__main__":
    unittest.main()
