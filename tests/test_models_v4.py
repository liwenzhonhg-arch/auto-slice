"""Task model selection, pinned snapshots and simulated scheduling integration."""
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import test_v4 as fixture
from v4_runtime.model_registry import ModelRegistry
from v4_runtime.plans import PresetStore, verify_task_weights

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "code"))
ROLES = ("asr", "llm", "embedding")


def pin(path):
    return {"path": str(path), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}


class RegistryTests(unittest.TestCase):
    def test_validation_pins_snapshots_and_presets(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            weight = root / "weights.bin"
            weight.write_bytes(b"model weights")
            models = {r: {"model_id": "base-" + r, "revision": "v1", "argv": ["/bin/echo"],
                          "base_url": "http://127.0.0.1"} for r in ROLES}
            variant = {"role": "llm", "model_id": "editor", "revision": "v2",
                       "argv": ["/bin/echo", str(weight)], "weights": [pin(weight)],
                       "adapter": {"thinking_mode": "disabled", "thinking_parameter": "thinking",
                                   "json_output": "json_object",
                                   "token_budget": "usage-calibrated", "prompt_template": "compact-v1",
                                   "batch_size": 4, "batch_measure": "characters", "output_strategy": "delta",
                                   "validation_policy": "strict", "failure_policy": "review-and-split"},
                       "parameters": {"seq": {"type": "int", "default": 4096, "min": 512, "max": 8192,
                                               "flag": "--max-seq"},
                                      "tokens": {"type": "int", "default": 256, "min": 1, "max": 2048,
                                                 "app": "llm_max_tokens"},
                                      "thinking": {"type": "bool", "default": False,
                                                   "flag": "--enable-thinking", "switch": True}}}
            registry = ModelRegistry({"models": models, "model_registry": {"editor": variant}}, root, {})
            raw = {"stages": {"correction": {"id": "editor", "parameters": {"seq": 2048}}}}
            snapshot = registry.snapshot(raw)
            editor = snapshot["stages"]["correction"]
            self.assertEqual(editor["weight_verification"], "verified")
            self.assertEqual(editor["application_parameters"], {
                "llm_max_tokens": 256, "llm_response_format": "json_object",
                "llm_token_budget_mode": "usage-calibrated", "llm_prompt_template": "compact-v1",
                "correction_batch_size": 4, "correction_batch_measure": "characters",
                "correction_mode": "optimized", "correction_validation_policy": "strict",
                "correction_failure_policy": "review-and-split"})
            self.assertEqual(editor["adapter"]["thinking_mode"], "disabled")
            self.assertFalse(editor["launch_parameters"]["thinking"]["passed"])
            self.assertEqual(editor["launch_parameters"]["seq"],
                             {"flag": "--max-seq", "value": 2048, "passed": True})
            self.assertEqual(registry.resolve("llm", editor)["argv"][-2:], ["--max-seq", "2048"])
            thinking = registry.snapshot({"stages": {"describe": {
                "id": "editor", "parameters": {"thinking": True}}}})["stages"]["describe"]
            thinking_argv = registry.resolve("llm", thinking)["argv"]
            self.assertEqual(thinking_argv[-1], "--enable-thinking")
            self.assertNotIn("true", thinking_argv)
            self.assertEqual(thinking["adapter"]["thinking_mode"], "enabled")
            self.assertEqual(thinking["launch_parameters"]["thinking"]["passed"], True)
            thinking_off = registry.snapshot({"stages": {"correction": {"id": "editor"}}})["stages"]["correction"]
            self.assertEqual(thinking_off["launch_parameters"]["thinking"],
                             {"flag": "--enable-thinking", "value": False, "passed": False})
            alternate = registry.snapshot({"stages": {"correction": {
                "id": "editor", "parameters": {"seq": 2048, "tokens": 512}}}})
            self.assertEqual(editor["launch_sha256"], alternate["stages"]["correction"]["launch_sha256"])
            self.assertEqual(registry.snapshot({"snapshot": snapshot}), snapshot)
            with self.assertRaisesRegex(ValueError, "weight SHA-256"):
                verify_task_weights(snapshot, {"timestamps_only": True, "descriptions": False}, "off")
            for choice in ({"id": "editor", "parameters": {"seq": True}},
                           {"id": "editor", "parameters": {"seq": 9000}},
                           {"id": "editor", "parameters": {"extra": 1}}, {"id": "asr"}):
                with self.assertRaises(ValueError):
                    registry.snapshot({"stages": {"correction": choice}})
            with self.assertRaises(ValueError):
                registry.snapshot({"stages": {"translate": {"id": "editor"}}})
            with self.assertRaises(ValueError):
                registry.snapshot({"stages": {"correction": None}})
            for flag in ("--host", "--max-seq"):
                bad = dict(variant, argv=variant["argv"] + ["--max-seq=4096"],
                           parameters={"value": {"type": "int", "default": 1, "flag": flag}})
                with self.assertRaises(ValueError):
                    ModelRegistry({"models": models, "model_registry": {"bad": bad}}, root, {})
            bad_adapter = dict(variant, adapter={"batch_size": True})
            with self.assertRaisesRegex(ValueError, "model adapter"):
                ModelRegistry({"models": models, "model_registry": {"bad-adapter": bad_adapter}}, root, {})
            changed = json.loads(json.dumps(snapshot))
            changed["stages"]["correction"]["revision"] = "other"
            with self.assertRaisesRegex(ValueError, "revision"):
                registry.snapshot({"snapshot": changed})
            store = PresetStore(root / "presets")
            store.save("edit", snapshot)
            self.assertEqual(store.load("edit"), snapshot)
            self.assertEqual(store.list(), ["edit"])
            with self.assertRaises(ValueError):
                store.save("../escape", snapshot)
            store.delete("edit")
            weight.write_bytes(b"modified weights")
            with self.assertRaisesRegex(ValueError, "SHA-256"):
                registry.snapshot({"snapshot": snapshot})


@unittest.skipUnless(sys.platform == "linux" and os.geteuid() != 0 and shutil.which("ffmpeg")
                     and shutil.which("ffprobe"), "Linux ordinary user and FFmpeg required")
class ModelIntegration(unittest.TestCase):
    setUp = fixture.V4Integration.setUp
    start_manager = fixture.V4Integration.start_manager
    stop_manager = fixture.V4Integration.stop_manager
    tearDown = fixture.V4Integration.tearDown
    rows = fixture.V4Integration.rows
    assert_exclusive = fixture.V4Integration.assert_exclusive

    def configure_registry(self, fail_file=None):
        self.stop_manager()
        alt_weight = self.root / "alt.weights"
        alt_weight.write_bytes(b"alternate weights")
        base = self.config["models"]["llm"]
        argv = list(base["argv"])
        argv[argv.index(str(self.root / "llm.weights"))] = str(alt_weight)
        argv += ["--model-id", "mock-llm-alt"]
        if fail_file:
            argv += ["--fail-start-file", str(fail_file)]
        self.config["model_registry"] = {"editor": {"role": "llm", "model_id": "mock-llm-alt",
            "revision": "alt-v1", "argv": argv, "weights": [pin(alt_weight)],
            "parameters": {"quality": {"type": "int", "default": 1, "min": 1, "max": 3, "flag": "--quality"},
                           "tokens": {"type": "int", "default": 128, "min": 16, "max": 1024,
                                      "app": "llm_max_tokens"}}}}
        self.start_manager()

    def media(self, name="sample", video=False):
        path = self.root / (name + (".mp4" if video else ".wav"))
        cmd = ["ffmpeg", "-v", "error", "-y"]
        if video:
            cmd += ["-f", "lavfi", "-i", "testsrc2=size=160x90:rate=10:duration=1.2"]
        cmd += ["-f", "lavfi", "-i", "sine=frequency=440:sample_rate=16000:duration=1.2"]
        if video:
            cmd += ["-shortest", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac"]
        subprocess.run(cmd + [str(path)], check=True)
        return path

    def run_scheduler(self, args, success=True):
        result = subprocess.run([sys.executable, str(ROOT / "code" / "run_v4.py"), *map(str, args),
                                 "--manager-url", self.url, "--token-file", str(self.token)],
                                env=self.env, capture_output=True, text=True, encoding="utf-8", timeout=180)
        if success and result.returncode:
            self.fail(result.stdout[-5000:] + "\n" + result.stderr[-2000:])
        if not success:
            self.assertNotEqual(result.returncode, 0, result.stdout)
        return result

    def test_stage_specific_plan_execution_and_cache(self):
        self.configure_registry()
        media = self.media(video=True)
        cfg = self.root / "selection.json"
        cfg.write_text(json.dumps({"stages": {"glossary": {"id": "editor", "parameters": {"quality": 3}},
            "correction": {"id": "editor", "parameters": {"quality": 1}},
            "describe": {"id": "editor", "parameters": {"quality": 2}},
            "titles": {"id": "editor", "parameters": {"quality": 2}}}}))
        out = self.root / "single" / "out"
        args = ["single", media, out, "--model-config", cfg]
        plan = json.loads(self.run_scheduler([*args, "--plan"]).stdout)
        self.assertFalse(self.rows())
        self.assertEqual([x["role"] for x in plan["model_load_order"]], ["asr", "llm", "llm", "embedding", "llm"])
        self.assertEqual([x["parameters"].get("quality") for x in plan["model_load_order"] if x["role"] == "llm"], [3, 1, 2])
        self.run_scheduler(args)
        starts = [r for r in self.rows() if r["kind"] == "start"]
        self.assertEqual([(r["role"], r["quality"]) for r in starts],
                         [("asr", 1), ("llm", 3), ("llm", 1), ("embedding", 1), ("llm", 2)])
        self.assertTrue(list(out.glob("*/*.mp4")))
        task = json.loads(next((out.parent / ".auto-slice-v4" / "tasks").glob("*.json")).read_text())
        from glossary_cache import identity as glossary_identity
        glossary_work = out / "_中间文件"
        expected_glossary_identity = glossary_identity(glossary_work, task["model_snapshot"]["stages"]["glossary"])
        stored_glossary_identity = json.loads((glossary_work / "glossary_identity.json").read_text())
        self.assertEqual(stored_glossary_identity, expected_glossary_identity,
                         {key: (stored_glossary_identity.get(key), expected_glossary_identity.get(key))
                          for key in set(stored_glossary_identity) | set(expected_glossary_identity)
                          if stored_glossary_identity.get(key) != expected_glossary_identity.get(key)})
        cached = json.loads(self.run_scheduler([*args, "--plan"]).stdout)
        self.assertEqual(cached["model_load_order"], [])
        self.run_scheduler(args)
        self.assertEqual(len(starts), len([r for r in self.rows() if r["kind"] == "start"]))
        self.assert_exclusive()

    def test_batch_isolation_switch_failure_and_resume(self):
        fail = self.root / "fail"
        fail.touch()
        self.configure_registry(fail)
        source = self.media()
        other = self.root / "other.wav"
        shutil.copyfile(source, other)
        jobs = []
        for n, (video, choice) in enumerate(((source, {"id": "editor"}),
                                              (other, {"id": "editor", "parameters": {"tokens": 256}}),
                                              (source, {"id": "llm"}))):
            path = self.root / f"job-{n}.json"
            path.write_text(json.dumps({"video": str(video), "model_config": {"stages": {"correction": choice}}}))
            jobs.append(path)
        out = self.root / "batch"
        args = ["batch", *jobs, "--out-root", out]
        plan = json.loads(self.run_scheduler([*args, "--plan"]).stdout)
        self.assertEqual(len({t["id"] for t in plan["tasks"]}), 3)
        self.run_scheduler(args, success=False)
        tasks = [json.loads(p.read_text()) for p in (out / ".auto-slice-v4" / "tasks").glob("*.json")]
        self.assertEqual(sorted(t["status"] for t in tasks), ["completed", "failed", "failed"])
        before = len(self.rows())
        fail.unlink()
        self.run_scheduler([*args, "--retry-failed"])
        new = self.rows()[before:]
        self.assertFalse(any(r["kind"] == "start" and r["role"] == "asr" for r in new))
        self.assertEqual(sum(r["kind"] == "start" and r["model_id"] == "mock-llm-alt" for r in new), 1)
        tokens = set()
        for path in (out / ".auto-slice-v4" / "tasks").glob("*.json"):
            task = json.loads(path.read_text())
            state = json.loads((Path(task["out"]) / "_中间文件" / "job_state.json").read_text())
            tokens.add(state["identity"]["stages"]["3"]["settings"]["llm_max_tokens"])
        self.assertTrue({128, 256} <= tokens)
        self.assert_exclusive()

    def test_stage_asr_embedding_cache_identity(self):
        self.configure_registry()
        self.stop_manager()
        for role, key, app, value, kind in (("asr", "asr-tuned", "asr_min_segment", 2.0, "float"),
                                              ("embedding", "embed-tuned", "embedding_batch_size", 1, "int")):
            base = self.config["models"][role]
            self.config["model_registry"][key] = {"role": role, "model_id": base["model_id"],
                "revision": base["revision"], "argv": list(base["argv"]), "weights": base["weights"],
                "parameters": {"value": {"type": kind, "default": value, "app": app}}}
        self.start_manager()
        media = self.media()
        cfg = self.root / "selection.json"
        cfg.write_text(json.dumps({"stages": {"asr": {"id": "asr-tuned"}, "plan": {"id": "embed-tuned"}}}))
        out = self.root / "single" / "out"
        args = ["single", media, out, "--model-config", cfg]
        self.run_scheduler(args)
        work = out / "_中间文件"
        state = json.loads((work / "job_state.json").read_text())["identity"]
        self.assertEqual(state["stages"]["1"]["settings"]["asr_min_segment"], 2.0)
        self.assertEqual(state["stages"]["4"]["settings"]["embedding_batch_size"], 1)
        def digest(value):
            return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
                                  separators=(",", ":")).encode()).hexdigest()
        self.assertEqual(json.loads((work / "asr_identity.json").read_text()), digest({
            "video_sha256": state["video_sha256"], "asr": state["stages"]["1"]["settings"], "format": 1}))
        (work / "stage_4_plan.json").unlink()
        (work / "stage_4.json").unlink()
        plan = json.loads(self.run_scheduler([*args, "--plan"]).stdout)
        self.assertEqual(next(p["action"] for p in plan["phases"] if p["phase"] == "plan"), "local")
        before = len(self.rows())
        self.run_scheduler(args)
        self.assertFalse(any(r["kind"] == "start" and r["role"] == "embedding" for r in self.rows()[before:]))
        before = len(self.rows())
        self.run_scheduler(["single", media, self.root / "imported" / "out", "--model-config", cfg,
                            "--reuse-from", out])
        self.assertFalse(any(r["kind"] == "start" and r["role"] in ("asr", "embedding")
                             for r in self.rows()[before:]))
        self.assert_exclusive()

    def test_http_presets_preview_and_batch(self):
        fail = self.root / "fail"
        self.configure_registry(fail)
        media = self.media()
        port = fixture.free_port()
        cfg = self.root / "app.json"
        cfg.write_text(json.dumps({"host": "127.0.0.1", "port": port, "data_dir": str(self.root / "data"),
            "log_dir": str(self.root / "logs"), "allowed_input_dirs": [str(self.root)], "api_keys": ["app-key"]}))
        env = dict(self.env, FLASHRT_CONFIG=str(cfg), AUTOSLICE_MANAGER_URL=self.url,
                   AUTOSLICE_MANAGER_TOKEN_FILE=str(self.token), AUTOSLICE_PRESET_DIR=str(self.root / "presets"))
        def request(path, body=None, method=None):
            req = urllib.request.Request(f"http://127.0.0.1:{port}" + path, method=method,
                data=json.dumps(body).encode() if body is not None else None,
                headers={"Authorization": "Bearer app-key", "Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=30) as response:
                return json.loads(response.read())
        with (self.root / "service.log").open("w") as log:
            proc = subprocess.Popen([sys.executable, str(ROOT / "code" / "service_v4.py")],
                                    env=env, stdout=log, stderr=subprocess.STDOUT)
            try:
                fixture.wait_for(lambda: request("/healthz").get("ok"))
                self.assertIn("editor", [m["id"] for m in request("/v1/models")["models"]])
                selection = {"stages": {"correction": {"id": "editor", "parameters": {"quality": 2}}}}
                preset = request("/v1/model-presets/edit", selection, "PUT")
                self.assertEqual(preset["snapshot"]["stages"]["correction"]["id"], "editor")
                template = request("/v1/plans/preview", {"mode": "single", "timestamps_only": True,
                                                        "model_preset": "edit"})
                self.assertEqual([m["role"] for m in template["model_load_order"]],
                                 ["asr", "llm", "llm", "embedding"])
                self.assertFalse(self.rows())
                body = {"mode": "batch", "items": [{"video_path": str(media)}], "model_preset": "edit"}
                plan = request("/v1/plans/preview", body)
                self.assertEqual(plan["mode"], "batch")
                self.assertFalse(self.rows())
                with self.assertRaises(urllib.error.HTTPError) as err:
                    request("/v1/model-presets/bad", {"stages": {"correction": {"id": "unknown"}}}, "PUT")
                self.assertEqual(err.exception.code, 422)
                job = request("/v1/batches", body)
                final = fixture.wait_for(lambda: (j if (j := request("/v1/jobs/" + job["id"]))["status"]
                                                  in ("done", "failed") else None), seconds=90)
                self.assertEqual(final["status"], "done", final)
                self.assertTrue(request("/v1/jobs/" + job["id"] + "/batch")["ready"])
                form = urllib.parse.urlencode({"video_path": str(media), "model_config": json.dumps(selection)}).encode()
                req = urllib.request.Request(f"http://127.0.0.1:{port}/v1/jobs", data=form,
                    headers={"Authorization": "Bearer app-key", "Content-Type": "application/x-www-form-urlencoded"})
                with urllib.request.urlopen(req, timeout=30) as response:
                    single = json.loads(response.read())
                self.assertEqual(single["params"]["model_snapshot"]["stages"]["correction"]["id"], "editor")
                final = fixture.wait_for(lambda: (j if (j := request("/v1/jobs/" + single["id"]))["status"]
                                                  in ("done", "failed") else None), seconds=90)
                self.assertEqual(final["status"], "done", final)
                fail.touch()
                mixed = request("/v1/batches", {"items": [
                    {"video_path": str(media), "model_config": {"stages": {"correction": {"id": "llm"}}}},
                    {"video_path": str(media), "model_preset": "edit"}]})
                final = fixture.wait_for(lambda: (j if (j := request("/v1/jobs/" + mixed["id"]))["status"]
                                                  in ("done", "failed") else None), seconds=90)
                self.assertEqual(final["status"], "failed", final)
                report = request("/v1/jobs/" + mixed["id"] + "/batch")["report"]
                failed = [t["id"] for t in report["tasks"] if t["status"] == "failed"]
                self.assertEqual(len(failed), 1)
                fail.unlink()
                request("/v1/jobs/" + mixed["id"] + "/batch/retry", {"task_ids": failed})
                final = fixture.wait_for(lambda: (j if (j := request("/v1/jobs/" + mixed["id"]))["status"]
                                                  in ("done", "failed") else None), seconds=90)
                self.assertEqual(final["status"], "done", final)
            finally:
                proc.terminate()
                proc.wait(timeout=20)
        self.assert_exclusive()
