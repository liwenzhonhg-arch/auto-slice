"""Cache identity for one-time terminology extraction."""
from pathlib import Path

import config
from state import digest_data, digest_file


def identity(work, model=None):
    work = Path(work)
    settings = {key: value for key, value in config.inference_identity(task_base=True).items()
                if key.startswith("llm_") and not key.endswith("_base_url")}
    if model:
        settings["llm_model"] = model["model_id"]
        settings["llm_bundle"] = model["revision"]
        settings["llm_launch_sha256"] = model["launch_sha256"]
        settings.update(model.get("application_parameters", {}))
    source = Path(__file__).with_name("step3_correct.py")
    return {
        "body_sha256": digest_file(work / "body.jsonl"),
        "step3_source_sha256": digest_file(source),
        "llm_settings": settings,
        "correction_domain": config._cfg["correction_domain"],
        "terms_sha256": digest_data(config.correction_terms()),
    }
