"""FlashRT application configuration. Environment variables override config.json."""
import json
import os
from pathlib import Path
from urllib.parse import urlsplit

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
DEFAULTS = {
    "asr_base_url": "http://127.0.0.1:8790",
    "asr_model": "",
    "asr_bundle": "",
    "asr_launch_sha256": "",
    "asr_api_key": "",
    "llm_base_url": "http://127.0.0.1:8791",
    "llm_model": "",
    "llm_bundle": "",
    "llm_launch_sha256": "",
    "llm_api_key": "",
    "embedding_base_url": "http://127.0.0.1:8792",
    "embedding_model": "",
    "embedding_bundle": "",
    "embedding_launch_sha256": "",
    "embedding_api_key": "",
    "request_timeout": 600,
    "http_retries": 2,
    "json_retries": 1,
    "validation_retries": 1,
    "correction_batch_size": 5,
    "correction_batch_strategy": "fixed",
    "correction_batch_measure": "sentences",
    "correction_batch_char_limit": 5000,
    "correction_batch_token_limit": 1800,
    "correction_validation_policy": "strict",
    "correction_failure_policy": "review-and-split",
    "correction_mode": "standard",
    "correction_output": "full",
    "correction_domain": "general",
    "custom_terms": [],
    "custom_terms_file": "",
    "llm_max_tokens": 512,
    "llm_context_limit": 4096,
    "llm_token_budget_mode": "safe-bytes",
    "llm_context_safety_tokens": 128,
    "llm_prompt_compaction": False,
    "llm_prompt_template": "standard-v1",
    "llm_chapter_join_summaries": False,
    "llm_response_format": "none",
    "llm_temperature": None,
    "embedding_batch_size": 8,
    "embedding_batch_supported": True,
    "asr_min_segment": 4.0,
    "asr_max_segment": 28.0,
    "asr_min_silence": 0.35,
    "asr_noise_db": -35,
    "asr_language": "zh",
    "asr_alignment_retries": 1,
    "asr_split_depth": 1,
    "asr_split_min_seconds": 8.0,
    "asr_allow_chunk_fallback": False,
    "asr_timing_policy": "compatible",
    "asr_save_raw": False,
    "host": "127.0.0.1",
    "port": 8000,
    "api_keys": [],
    "data_dir": str(ROOT / "data"),
    "log_dir": str(ROOT / "data" / "logs"),
    "allowed_input_dirs": [],
    "default_target": [120, 210],
    "chapter_mode": "balanced",
    "max_upload_gb": 20,
}

def load_config():
    cfg = dict(DEFAULTS)
    path = Path(os.environ.get("FLASHRT_CONFIG", HERE / "config.json"))
    if path.exists():
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("Configuration must be a JSON object")
        unknown = set(data) - set(cfg)
        if unknown:
            raise ValueError("Unknown configuration keys: " + ", ".join(sorted(unknown)))
        cfg.update(data)
    elif "FLASHRT_CONFIG" in os.environ:
        raise FileNotFoundError("FLASHRT_CONFIG file does not exist")
    for key, default in DEFAULTS.items():
        value = os.environ.get("FLASHRT_" + key.upper())
        if value is not None:
            cfg[key] = json.loads(value) if isinstance(default, (list, int, float, bool)) or key == "llm_temperature" else value
    if "SMARTSLICE_API_KEYS" in os.environ and "FLASHRT_API_KEYS" not in os.environ:
        cfg["api_keys"] = [v.strip() for v in os.environ["SMARTSLICE_API_KEYS"].split(",") if v.strip()]
    if "SMARTSLICE_DATA" in os.environ and "FLASHRT_DATA_DIR" not in os.environ:
        cfg["data_dir"] = os.environ["SMARTSLICE_DATA"]
    for key in ("data_dir", "log_dir"):
        path = Path(cfg[key]).expanduser()
        cfg[key] = str((path if path.is_absolute() else ROOT / path).resolve())
    cfg["allowed_input_dirs"] = [str((Path(p).expanduser() if Path(p).expanduser().is_absolute()
                                      else ROOT / Path(p).expanduser()).resolve()) for p in cfg["allowed_input_dirs"]]
    for key in ("asr_base_url", "llm_base_url", "embedding_base_url"):
        url = urlsplit(cfg[key])
        if url.scheme not in ("http", "https") or not url.hostname or url.username or url.password or url.query or url.fragment:
            raise ValueError("Invalid service URL: " + key)
        cfg[key] = cfg[key].rstrip("/")
    for key in ("request_timeout", "llm_max_tokens", "llm_context_limit", "embedding_batch_size",
                "asr_min_segment", "asr_max_segment", "asr_min_silence", "port"):
        if not isinstance(cfg[key], (int, float)) or cfg[key] <= 0:
            raise ValueError("Configuration must be positive: " + key)
    if cfg["asr_max_segment"] < cfg["asr_min_segment"] or cfg["llm_max_tokens"] >= cfg["llm_context_limit"]:
        raise ValueError("Invalid segment or context limits")
    if not 0 <= cfg["http_retries"] <= 5 or not 0 <= cfg["json_retries"] <= 3:
        raise ValueError("Retry limits out of range")
    if cfg["llm_response_format"] not in ("none", "json_object"):
        raise ValueError("llm_response_format must be none or json_object")
    if cfg["llm_token_budget_mode"] not in ("safe-bytes", "usage-calibrated"):
        raise ValueError("llm_token_budget_mode must be safe-bytes or usage-calibrated")
    if cfg["llm_prompt_template"] not in ("standard-v1", "compact-v1", "delta-v1"):
        raise ValueError("llm_prompt_template must be standard-v1, compact-v1 or delta-v1")
    if type(cfg["llm_context_safety_tokens"]) is not int or not 0 <= cfg["llm_context_safety_tokens"] <= 4096:
        raise ValueError("llm_context_safety_tokens must be between 0 and 4096")
    if type(cfg["llm_prompt_compaction"]) is not bool:
        raise ValueError("llm_prompt_compaction must be boolean")
    if type(cfg["llm_chapter_join_summaries"]) is not bool:
        raise ValueError("llm_chapter_join_summaries must be boolean")
    if type(cfg["validation_retries"]) is not int or not 0 <= cfg["validation_retries"] <= 3:
        raise ValueError("validation_retries must be between 0 and 3")
    if type(cfg["correction_batch_size"]) is not int or not 1 <= cfg["correction_batch_size"] <= 50:
        raise ValueError("correction_batch_size must be between 1 and 50")
    if cfg["correction_batch_strategy"] not in ("fixed", "adaptive"):
        raise ValueError("correction_batch_strategy must be fixed or adaptive")
    if cfg["correction_batch_measure"] not in ("sentences", "characters", "tokens"):
        raise ValueError("correction_batch_measure must be sentences, characters or tokens")
    if cfg["correction_validation_policy"] != "strict":
        raise ValueError("correction_validation_policy must remain strict")
    if cfg["correction_failure_policy"] not in ("review-and-split", "fail-fast"):
        raise ValueError("correction_failure_policy must be review-and-split or fail-fast")
    for key in ("correction_batch_char_limit", "correction_batch_token_limit"):
        if type(cfg[key]) is not int or not 1 <= cfg[key] <= 1000000:
            raise ValueError(key + " must be between 1 and 1000000")
    if type(cfg["asr_alignment_retries"]) is not int or not 0 <= cfg["asr_alignment_retries"] <= 3:
        raise ValueError("asr_alignment_retries must be between 0 and 3")
    if type(cfg["asr_split_depth"]) is not int or not 0 <= cfg["asr_split_depth"] <= 3:
        raise ValueError("asr_split_depth must be between 0 and 3")
    if type(cfg["asr_split_min_seconds"]) not in (int, float) or not 1 <= cfg["asr_split_min_seconds"] <= 300:
        raise ValueError("asr_split_min_seconds must be between 1 and 300")
    if type(cfg["asr_allow_chunk_fallback"]) is not bool:
        raise ValueError("asr_allow_chunk_fallback must be boolean")
    if cfg["asr_timing_policy"] not in ("strict", "compatible", "estimate"):
        raise ValueError("asr_timing_policy must be strict, compatible or estimate")
    if type(cfg["asr_save_raw"]) is not bool:
        raise ValueError("asr_save_raw must be boolean")
    if cfg["correction_mode"] not in ("standard", "optimized", "fast", "hybrid", "off"):
        raise ValueError("correction_mode must be standard, optimized, fast, hybrid or off")
    if cfg["correction_output"] not in ("full", "sparse"):
        raise ValueError("correction_output must be full or sparse")
    if cfg["correction_domain"] not in ("general", "technology", "medical"):
        raise ValueError("correction_domain must be general, technology or medical")
    if not isinstance(cfg["custom_terms"], list) or any(not isinstance(t, str) or not t.strip() for t in cfg["custom_terms"]):
        raise ValueError("custom_terms must contain nonempty strings")
    if cfg["chapter_mode"] not in ("balanced", "strict", "semantic"):
        raise ValueError("chapter_mode must be balanced, strict or semantic")
    target = cfg["default_target"]
    if target is not None and (not isinstance(target, list) or len(target) != 2
            or any(type(x) not in (int, float) or not 0 < x < float("inf") for x in target)
            or target[0] >= target[1]):
        raise ValueError("default_target must be null or [min_seconds, max_seconds]")
    return cfg

def correction_terms():
    """Read optional local terms without sending file paths to the model."""
    terms = list(_cfg["custom_terms"])
    if _cfg["custom_terms_file"]:
        path = Path(_cfg["custom_terms_file"]).expanduser()
        if not path.is_absolute():
            path = ROOT / path
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, list) or any(not isinstance(t, str) or not t.strip() for t in data):
            raise ValueError("custom_terms_file must contain a JSON array of nonempty strings")
        terms.extend(data)
    return list(dict.fromkeys(t.strip() for t in terms))

_cfg = load_config()
_identity_cfg = None
if os.environ.get("AUTOSLICE_V4_STAGE_MODEL"):
    stage_model = json.loads(os.environ["AUTOSLICE_V4_STAGE_MODEL"])
    role = stage_model["role"]
    if role not in ("asr", "llm", "embedding"):
        raise ValueError("Invalid V4 stage model role")
    _identity_cfg = dict(_cfg)
    _cfg[role + "_model"] = stage_model["model_id"]
    _cfg[role + "_bundle"] = stage_model["revision"]
    _cfg[role + "_launch_sha256"] = stage_model["launch_sha256"]
    for key, value in stage_model.get("application_parameters", {}).items():
        if key not in _cfg or not key.startswith(role + "_") or key.endswith("_api_key"):
            raise ValueError("Invalid V4 stage parameter")
        _cfg[key] = value
    if (_cfg["llm_max_tokens"] >= _cfg["llm_context_limit"]
            or _cfg["asr_max_segment"] < _cfg["asr_min_segment"]):
        raise ValueError("Invalid V4 stage model limits")

def inference_identity(task_base=False):
    """Non-secret settings that can change generated results."""
    cfg = _identity_cfg if task_base and _identity_cfg is not None else _cfg
    return {k: v for k, v in cfg.items() if k.startswith(("asr_", "llm_", "embedding_"))
            and k != "asr_save_raw" and not k.endswith("_api_key")
            and not (k.endswith("_launch_sha256") and not v)}
