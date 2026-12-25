"""Validated, model-neutral inference policy for Model Registry LLM entries."""

ADAPTER_ENUMS = {
    "thinking_mode": ("unknown", "disabled", "enabled"),
    "json_output": ("none", "json_object"),
    "token_budget": ("safe-bytes", "usage-calibrated"),
    "prompt_template": ("standard-v1", "compact-v1", "delta-v1"),
    "batch_measure": ("sentences", "characters", "tokens"),
    "output_strategy": ("full", "sparse", "delta"),
    "correction_mode": ("standard", "optimized", "fast", "hybrid", "off"),
    "validation_policy": ("strict",),
    "failure_policy": ("review-and-split", "fail-fast"),
}
ADAPTER_INTS = {
    "batch_size": (1, 50),
    "batch_char_limit": (1, 1000000),
    "batch_token_limit": (1, 1000000),
    "max_tokens": (1, 1000000),
    "context_limit": (2, 1000000),
}
ADAPTER_KEYS = set(ADAPTER_ENUMS) | set(ADAPTER_INTS) | {"thinking_parameter"}


def validate_adapter(value, role="llm"):
    if value is None:
        return {}
    if role != "llm" or not isinstance(value, dict) or set(value) - ADAPTER_KEYS:
        raise ValueError("Invalid or unsupported model adapter fields")
    result = dict(value)
    for key, choices in ADAPTER_ENUMS.items():
        if key in result and result[key] not in choices:
            raise ValueError(f"Invalid model adapter value for {key}")
    for key, (minimum, maximum) in ADAPTER_INTS.items():
        if key in result and (type(result[key]) is not int or not minimum <= result[key] <= maximum):
            raise ValueError(f"Invalid model adapter value for {key}")
    if "thinking_parameter" in result and (not isinstance(result["thinking_parameter"], str)
                                            or not result["thinking_parameter"]):
        raise ValueError("Invalid model adapter value for thinking_parameter")
    if result.get("thinking_mode", "unknown") != "unknown" and not result.get("thinking_parameter"):
        raise ValueError("A known thinking_mode requires a declared thinking_parameter")
    if "context_limit" in result and "max_tokens" in result and result["max_tokens"] >= result["context_limit"]:
        raise ValueError("Model adapter max_tokens must be below context_limit")
    return result


def application_parameters(adapter):
    """Map portable adapter policy onto the application's existing settings."""
    adapter = validate_adapter(adapter)
    mapped = {}
    direct = {
        "json_output": "llm_response_format",
        "token_budget": "llm_token_budget_mode",
        "prompt_template": "llm_prompt_template",
        "batch_size": "correction_batch_size",
        "batch_measure": "correction_batch_measure",
        "batch_char_limit": "correction_batch_char_limit",
        "batch_token_limit": "correction_batch_token_limit",
        "max_tokens": "llm_max_tokens",
        "context_limit": "llm_context_limit",
        "correction_mode": "correction_mode",
        "validation_policy": "correction_validation_policy",
        "failure_policy": "correction_failure_policy",
    }
    for source, target in direct.items():
        if source in adapter:
            mapped[target] = adapter[source]
    if adapter.get("output_strategy") == "delta":
        mapped["correction_mode"] = "optimized"
    elif adapter.get("output_strategy") in ("full", "sparse"):
        mapped["correction_output"] = adapter["output_strategy"]
    return mapped
