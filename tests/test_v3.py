import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "code"))
import config
import step1_asr
import step3_correct as correction
from flashrt_client import ResponseError

class V3Tests(unittest.TestCase):
    def test_sparse_ids_and_unchanged_text(self):
        batch = [{"id": 3, "text": "原文"}, {"id": 4, "text": "第二句"}]
        self.assertEqual(correction.validate_fixed({"fixed": [{"id": "4", "text": "第二句修正"}]}, batch, True), ["原文", "第二句修正"])
        self.assertEqual(correction.validate_fixed({"fixed": []}, batch, True), ["原文", "第二句"])
        for fixed in ([{"id": 7, "text": "x"}], [{"id": 3, "text": "x"}, {"id": "3", "text": "y"}],
                      [{"id": 3, "text": " "}], [{"id": 3, "text": 2}]):
            with self.subTest(fixed=fixed), self.assertRaises(ResponseError):
                correction.validate_fixed({"fixed": fixed}, batch, True)

    def test_off_does_not_call_model_and_preserves_timing(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as temp, patch.dict(config._cfg, {"correction_mode": "off"}), \
             patch.object(correction, "chat", side_effect=AssertionError("must not call model")):
            work = Path(temp)
            original = {"id": 1, "start": 1.25, "end": 3.5, "text": "测试"}
            (work / "body.jsonl").write_text(json.dumps(original, ensure_ascii=False), encoding="utf-8")
            correction.main(work)
            actual = json.loads((work / "body_fixed.jsonl").read_text(encoding="utf-8"))
            self.assertTrue(all(actual[k] == v for k, v in original.items()))
            self.assertTrue((work / "glossary.json").exists())

    def test_zero_length_word_is_not_accepted_as_real_timing(self):
        obj = {"text": "啊。", "segments": [{"start": 0, "end": 0, "text": "啊。"}],
               "words": [{"word": "啊", "start": 0, "end": 0}]}
        with self.assertRaises(ResponseError):
            step1_asr.parse_transcript(obj, 27.99)

if __name__ == "__main__":
    unittest.main()
