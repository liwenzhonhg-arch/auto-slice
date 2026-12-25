"""Host-owned model definitions, validated choices and portable task snapshots."""
import hashlib
import json
import math
import re
import threading
from pathlib import Path
from .model_adapter import application_parameters as adapter_application_parameters
from .model_adapter import validate_adapter

ROLES = ("asr", "llm", "embedding")
STAGE_ROLES = {"asr": "asr", "glossary": "llm", "correction": "llm", "plan": "embedding",
               "describe": "llm", "titles": "llm"}
IDENTIFIER = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}\Z")
APP_PARAMETERS = {
    "asr": {"asr_language", "asr_min_segment", "asr_max_segment", "asr_min_silence",
            "asr_noise_db", "asr_alignment_retries", "asr_split_depth", "asr_split_min_seconds",
            "asr_allow_chunk_fallback"},
    "llm": {"llm_max_tokens", "llm_context_limit", "llm_token_budget_mode", "llm_context_safety_tokens",
            "llm_prompt_compaction", "llm_prompt_template", "llm_chapter_join_summaries", "llm_temperature",
            "llm_response_format", "correction_mode", "correction_output", "correction_batch_size",
            "correction_batch_strategy", "correction_batch_measure", "correction_batch_char_limit",
            "correction_batch_token_limit", "correction_validation_policy", "correction_failure_policy"},
    "embedding": {"embedding_batch_size", "embedding_batch_supported"},
}
APP_TYPES = {
    "asr_language": str, "asr_min_segment": float, "asr_max_segment": float,
    "asr_min_silence": float, "asr_noise_db": float, "asr_alignment_retries": int,
    "asr_split_depth": int, "asr_split_min_seconds": float, "asr_allow_chunk_fallback": bool,
    "llm_max_tokens": int, "llm_context_limit": int, "llm_temperature": float,
    "llm_token_budget_mode": str, "llm_context_safety_tokens": int, "llm_prompt_compaction": bool,
    "llm_prompt_template": str, "llm_chapter_join_summaries": bool,
    "llm_response_format": str, "embedding_batch_size": int, "embedding_batch_supported": bool,
    "correction_mode": str, "correction_output": str, "correction_batch_size": int,
    "correction_batch_strategy": str, "correction_batch_measure": str,
    "correction_batch_char_limit": int, "correction_batch_token_limit": int,
    "correction_validation_policy": str, "correction_failure_policy": str,
}
APP_BOUNDS = {"asr_min_segment": (0.01, 3600), "asr_max_segment": (0.01, 3600),
              "asr_min_silence": (0.001, 3600), "asr_noise_db": (-100, 0),
              "asr_alignment_retries": (0, 3), "asr_split_depth": (0, 3),
              "asr_split_min_seconds": (1, 300), "llm_max_tokens": (1, 1000000),
              "llm_context_limit": (2, 1000000), "llm_temperature": (0, 2),
              "embedding_batch_size": (1, 65536), "correction_batch_size": (1, 50),
              "correction_batch_char_limit": (1, 1000000), "correction_batch_token_limit": (1, 1000000)}


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def digest(value):
    return hashlib.sha256(canonical(value).encode("utf-8")).hexdigest()


def validate_value(name, value, spec):
    kind = spec["type"]
    valid = {"int": type(value) is int, "float": type(value) in (int, float) and math.isfinite(value),
             "bool": type(value) is bool, "string": isinstance(value, str) and len(value) <= 128}
    if not valid.get(kind, False):
        raise ValueError(f"Invalid type for parameter {name}")
    if "choices" in spec and value not in spec["choices"]:
        raise ValueError(f"Invalid choice for parameter {name}")
    if kind in ("int", "float"):
        if "min" in spec and value < spec["min"] or "max" in spec and value > spec["max"]:
            raise ValueError(f"Parameter {name} is outside its supported range")
    if kind == "string" and "choices" not in spec:
        raise ValueError(f"String parameter {name} requires explicit choices")
    return value


class ModelRegistry:
    def __init__(self, cfg, config_dir, runtime_env):
        self.entries = {}
        self.runtime_env = runtime_env
        self.hash_cache = {}
        self.hash_lock = threading.Lock()
        for role in ROLES:
            self.add(role, role, cfg["models"][role], config_dir, default=True)
        extra = cfg.get("model_registry", {})
        if not isinstance(extra, dict):
            raise ValueError("model_registry must be an object")
        for key, entry in extra.items():
            if not isinstance(entry, dict) or entry.get("role") not in ROLES or key in self.entries:
                raise ValueError("Invalid or duplicate model_registry entry")
            role = entry["role"]
            model = dict(entry)
            model["base_url"] = cfg["models"][role]["base_url"]
            if "api_key_env" not in model and "api_key_env" in cfg["models"][role]:
                model["api_key_env"] = cfg["models"][role]["api_key_env"]
            if "probe_audio" not in model and "probe_audio" in cfg["models"][role]:
                model["probe_audio"] = cfg["models"][role]["probe_audio"]
            self.add(key, role, model, config_dir)

    def add(self, key, role, model, directory, default=False):
        if not isinstance(key, str) or not IDENTIFIER.fullmatch(key):
            raise ValueError("Invalid model registry ID")
        if not all(isinstance(model.get(k), str) and model[k].strip() for k in ("model_id", "revision")):
            raise ValueError(f"{key}: model_id and revision are required")
        if "resident_peak_bytes" in model and (type(model["resident_peak_bytes"]) is not int
                                                or model["resident_peak_bytes"] <= 0):
            raise ValueError(f"{key}: resident_peak_bytes must be a positive integer")
        argv = model.get("argv")
        if not isinstance(argv, list) or not argv or any(not isinstance(a, str) or not a or "\0" in a for a in argv):
            raise ValueError(f"{key}: argv must be a nonempty string array")
        if model.get("probe_audio"):
            p = Path(model["probe_audio"]).expanduser()
            p = (directory / p).resolve() if not p.is_absolute() else p.resolve()
            if not p.is_file() or p.stat().st_size > 2 * 1024 * 1024:
                raise ValueError(f"{key}: invalid probe_audio")
            model = dict(model, probe_audio=str(p))
        weights = model.get("weights", [])
        if not isinstance(weights, list) or not default and not weights:
            raise ValueError(f"{key}: weights must list pinned files for registered variants")
        pins = []
        for item in weights:
            if (not isinstance(item, dict) or set(item) != {"path", "sha256"}
                    or not isinstance(item["path"], str) or not item["path"]
                    or not isinstance(item["sha256"], str) or not re.fullmatch(r"[0-9a-f]{64}", item["sha256"])):
                raise ValueError(f"{key}: invalid weight pin")
            p = Path(item["path"]).expanduser()
            pins.append(((directory / p).resolve() if not p.is_absolute() else p.resolve(), item["sha256"]))
        specs = model.get("parameters", {})
        if not isinstance(specs, dict):
            raise ValueError(f"{key}: parameters must be an object")
        flags, app_keys = set(), set()
        for name, spec in specs.items():
            if (not isinstance(name, str) or not IDENTIFIER.fullmatch(name) or not isinstance(spec, dict)
                    or set(spec) - {"type", "default", "min", "max", "choices", "flag", "app", "switch"}
                    or spec.get("type") not in ("int", "float", "bool", "string") or "default" not in spec
                    or ("flag" in spec) == ("app" in spec)):
                raise ValueError(f"{key}: invalid parameter definition")
            if "switch" in spec and (spec["switch"] is not True or "flag" not in spec or spec["type"] != "bool"):
                raise ValueError(f"{key}: switch parameters must be boolean launch flags")
            if "choices" in spec and (not isinstance(spec["choices"], list) or not spec["choices"]):
                raise ValueError(f"{key}: invalid choices for {name}")
            for bound in ("min", "max"):
                if bound in spec and (type(spec[bound]) not in (int, float) or not math.isfinite(spec[bound])):
                    raise ValueError(f"{key}: invalid bound for {name}")
            if "min" in spec and "max" in spec and spec["min"] > spec["max"]:
                raise ValueError(f"{key}: invalid range for {name}")
            validate_value(name, spec["default"], spec)
            if "flag" in spec:
                flag = spec["flag"]
                fixed_flags = {"--host", "--port", "--listen", "--bind", "--model", "--model-path", "--bundle", "--weights"}
                if (not isinstance(flag, str) or not re.fullmatch(r"--[a-zA-Z][a-zA-Z0-9_-]*", flag)
                        or flag in flags or flag in fixed_flags
                        or any(arg == flag or arg.startswith(flag + "=") for arg in argv)):
                    raise ValueError(f"{key}: invalid or duplicate launch flag for {name}")
                flags.add(flag)
            else:
                app = spec["app"]
                if app not in APP_PARAMETERS[role] or app in app_keys:
                    raise ValueError(f"{key}: unsupported application parameter {name}")
                expected = APP_TYPES[app]
                actual = {"int": int, "float": float, "bool": bool, "string": str}[spec["type"]]
                if actual != expected:
                    raise ValueError(f"{key}: wrong type for {app}")
                self.validate_app(app, spec["default"])
                app_keys.add(app)
        adapter = validate_adapter(model.get("adapter"), role)
        if "thinking_parameter" in adapter:
            spec = specs.get(adapter["thinking_parameter"])
            if (role != "llm" or not spec or spec.get("type") != "bool"
                    or "flag" not in spec or spec.get("switch") is not True):
                raise ValueError(f"{key}: thinking_parameter must name a declared boolean switch")
        self.entries[key] = {"role": role, "model": model, "pins": pins,
                             "specs": specs, "adapter": adapter}

    @staticmethod
    def validate_app(key, value):
        if key in APP_BOUNDS and not APP_BOUNDS[key][0] <= value <= APP_BOUNDS[key][1]:
            raise ValueError(f"Invalid application parameter {key}")
        if key == "llm_response_format" and value not in ("none", "json_object"):
            raise ValueError("Invalid LLM response format")
        if key == "llm_token_budget_mode" and value not in ("safe-bytes", "usage-calibrated"):
            raise ValueError("Invalid LLM token budget mode")
        if key == "llm_prompt_template" and value not in ("standard-v1", "compact-v1", "delta-v1"):
            raise ValueError("Invalid LLM prompt template")
        if key == "llm_context_safety_tokens" and not 0 <= value <= 4096:
            raise ValueError("Invalid LLM context safety reserve")
        choices = {
            "correction_mode": ("standard", "optimized", "fast", "hybrid", "off"),
            "correction_output": ("full", "sparse"),
            "correction_batch_strategy": ("fixed", "adaptive"),
            "correction_batch_measure": ("sentences", "characters", "tokens"),
            "correction_validation_policy": ("strict",),
            "correction_failure_policy": ("review-and-split", "fail-fast"),
        }
        if key in choices and value not in choices[key]:
            raise ValueError(f"Invalid application parameter {key}")

    def verify_weights(self, key):
        entry = self.entries[key]
        pins = entry["pins"]
        roots = []
        for arg in entry["model"]["argv"]:
            candidate = Path(arg.split("=", 1)[-1] if arg.startswith("--") and "=" in arg else arg)
            if candidate.is_absolute():
                roots.append(candidate.resolve())
        for path, expected in pins:
            try:
                st = path.stat()
                if not path.is_file():
                    raise OSError("not a file")
                if not any(path == root or root != root.parent and root.is_dir() and root in path.parents
                           for root in roots):
                    raise ValueError(f"{key}: a pinned weight is outside the launch model path")
                stamp = (str(path), st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
                with self.hash_lock:
                    actual = self.hash_cache.get(stamp)
                    if actual is None:
                        h = hashlib.sha256()
                        with path.open("rb") as f:
                            for chunk in iter(lambda: f.read(1024 * 1024), b""):
                                h.update(chunk)
                        after = path.stat()
                        if (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns) != stamp[1:]:
                            raise ValueError(f"{key}: a weight file changed while hashing")
                        actual = h.hexdigest()
                        self.hash_cache[stamp] = actual
            except OSError as exc:
                raise ValueError(f"{key}: a configured weight file is unavailable") from exc
            if actual != expected:
                raise ValueError(f"{key}: weight SHA-256 mismatch")

    def resolve(self, role, choice=None, verify=False, require_weights=False):
        if role not in ROLES or choice is not None and not isinstance(choice, dict):
            raise ValueError("Invalid model choice")
        choice = choice or {}
        if set(choice) - {"id", "parameters", "role", "model_id", "revision", "launch_sha256",
                          "launch_parameters", "weights_sha256", "weight_verification", "application_parameters",
                          "adapter"}:
            raise ValueError("Unknown model choice fields")
        key = choice.get("id", role)
        if not isinstance(key, str) or key not in self.entries or self.entries[key]["role"] != role:
            raise ValueError(f"Model is not registered for {role}")
        entry = self.entries[key]
        model, specs, pins, adapter = entry["model"], entry["specs"], entry["pins"], entry["adapter"]
        supplied = choice.get("parameters", {})
        if not isinstance(supplied, dict) or set(supplied) - set(specs):
            raise ValueError(f"Unsupported parameters for {key}")
        params = {name: validate_value(name, supplied.get(name, spec["default"]), spec)
                  for name, spec in specs.items()}
        adapter = dict(adapter)
        thinking_parameter = adapter.get("thinking_parameter")
        if thinking_parameter and adapter.get("thinking_mode") != "unknown":
            if thinking_parameter not in supplied:
                params[thinking_parameter] = adapter["thinking_mode"] == "enabled"
            else:
                adapter["thinking_mode"] = "enabled" if params[thinking_parameter] else "disabled"
        app = adapter_application_parameters(adapter)
        for name, spec in specs.items():
            if "app" in spec and (spec["app"] not in app or name in supplied):
                app[spec["app"]] = params[name]
        for name, value in app.items():
            self.validate_app(name, value)
        if ("llm_max_tokens" in app and "llm_context_limit" in app
                and app["llm_max_tokens"] >= app["llm_context_limit"]):
            raise ValueError("LLM max tokens must be below its context limit")
        if ("asr_min_segment" in app and "asr_max_segment" in app
                and app["asr_min_segment"] > app["asr_max_segment"]):
            raise ValueError("Invalid ASR segment limits")
        if require_weights and not pins:
            raise ValueError(f"{key}: configure pinned weight files before selecting this model")
        if verify and pins:
            self.verify_weights(key)
        argv = list(model["argv"])
        for name, spec in specs.items():
            if "flag" in spec:
                value = params[name]
                if spec.get("switch"):
                    if value:
                        argv.append(spec["flag"])
                else:
                    argv.extend([spec["flag"], str(value).lower() if type(value) is bool else str(value)])
        launch = {"argv": argv, "runtime_env": self.runtime_env}
        if pins:
            launch["weights_sha256"] = [sha for _, sha in pins]
        public = {"id": key, "role": role, "model_id": model["model_id"], "revision": model["revision"],
                  "launch_sha256": digest(launch), "parameters": params,
                  "launch_parameters": {name: {"flag": spec["flag"], "value": params[name],
                                                "passed": not spec.get("switch") or params[name] is True}
                                        for name, spec in specs.items() if "flag" in spec},
                  "adapter": adapter,
                  "application_parameters": app,
                  "weights_sha256": [sha for _, sha in pins],
                  "weight_verification": "verified" if verify and pins else "pinned" if pins else "not_configured"}
        for field in ("role", "model_id", "revision", "launch_sha256", "launch_parameters", "adapter",
                      "weights_sha256", "application_parameters"):
            if field in choice and choice[field] != public[field]:
                raise ValueError(f"{key}: saved {field} no longer matches the host registry")
        return dict(model, argv=argv, launch_sha256=public["launch_sha256"], public=public, app=app)

    def catalog(self):
        return [{"id": key, "role": entry["role"], "model_id": entry["model"]["model_id"],
                 "revision": entry["model"]["revision"], "default": key == entry["role"],
                 "weights_pinned": bool(entry["pins"]), "parameters": entry["specs"],
                 "adapter": entry["adapter"],
                 "resident_peak_bytes": entry["model"].get("resident_peak_bytes"),
                 "weights_status": ("not_configured" if not entry["pins"] else "available"
                                    if all(p.is_file() for p, _ in entry["pins"]) else "unavailable"),
                 "serve_configured": True if "serve" in entry["model"]["argv"] else None}
                for key, entry in self.entries.items()]

    def snapshot(self, request):
        if not isinstance(request, dict) or set(request) - {"models", "stages", "snapshot"}:
            raise ValueError("Expected models, stages or snapshot")
        if "snapshot" in request:
            if len(request) != 1:
                raise ValueError("Specify a snapshot or model selections")
            saved = request["snapshot"]
            if (not isinstance(saved, dict) or set(saved) - {"format", "models", "stages"} or saved.get("format") != 1
                    or not isinstance(saved.get("models"), dict) or set(saved["models"]) != set(ROLES)):
                raise ValueError("Invalid model snapshot")
            choices = saved["models"]
            stages = saved.get("stages", {})
            if not isinstance(stages, dict) or set(stages) - set(STAGE_ROLES):
                raise ValueError("Unknown model stage")
            if any(not isinstance(v, dict) or not all(k in v for k in ("id", "model_id", "revision", "launch_sha256", "parameters", "weights_sha256"))
                   for v in list(choices.values()) + list(stages.values())):
                raise ValueError("Incomplete model snapshot")
            strict = False
        else:
            choices = request.get("models", {})
            stages = request.get("stages", {})
            if (not isinstance(choices, dict) or set(choices) - set(ROLES)
                    or not isinstance(stages, dict) or set(stages) - set(STAGE_ROLES)):
                raise ValueError("Unknown model role or stage")
            if any(not isinstance(v, dict) for v in list(choices.values()) + list(stages.values())):
                raise ValueError("Model choices must be objects")
            strict = True
        models = {}
        for role in ROLES:
            choice = choices.get(role)
            key = (choice or {}).get("id", role) if isinstance(choice, dict) or choice is None else None
            # Legacy defaults without pins remain usable for existing jobs. Variants always require pins.
            require = role in choices and (strict or key != role)
            models[role] = self.resolve(role, choice, verify=True, require_weights=require)["public"]
        resolved_stages = {}
        for stage, choice in stages.items():
            role = STAGE_ROLES[stage]
            key = (choice or {}).get("id", role) if isinstance(choice, dict) or choice is None else None
            resolved_stages[stage] = self.resolve(role, choice, verify=True,
                                                 require_weights=strict or key != role)["public"]
        result = {"format": 1, "models": models}
        if resolved_stages:
            result["stages"] = resolved_stages
        return result
