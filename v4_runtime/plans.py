"""Task model documents, private presets and shared phase ordering."""
import json
import os
import tempfile
from pathlib import Path

from .model_registry import IDENTIFIER, STAGE_ROLES, canonical

PHASES = ("prepare", "asr", "glossary", "correction", "plan", "describe", "titles", "export")
PHASE_ROLE = STAGE_ROLES


def read_document(path):
    return json.loads(Path(path).expanduser().read_text(encoding="utf-8"))


def resolve_document(client, document):
    if not isinstance(document, dict):
        raise ValueError("Model configuration must be a JSON object")
    if "format" in document:
        return client.validate(snapshot=document)
    if not document or set(document) - {"models", "stages"}:
        raise ValueError("Model configuration must contain models or stages")
    if any(not isinstance(value, dict) for value in document.values()):
        raise ValueError("Model roles and stages must be objects")
    return client.validate(selection=document.get("models", {}), stages=document.get("stages", {}))


def preset_root():
    return Path(os.environ.get("AUTOSLICE_PRESET_DIR", "~/.config/auto-slice-v4/presets")).expanduser().resolve()


class PresetStore:
    def __init__(self, root=None):
        self.root = Path(root).resolve() if root else preset_root()

    def path(self, name):
        if not isinstance(name, str) or not IDENTIFIER.fullmatch(name):
            raise ValueError("Preset name must contain 1–64 letters, digits, underscores or hyphens")
        return self.root / (name + ".json")

    def save(self, name, snapshot):
        path = self.path(name)
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd, temp = tempfile.mkstemp(prefix=".preset-", suffix=".tmp", dir=self.root)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump({"name": name, "snapshot": snapshot}, f, ensure_ascii=False, indent=2, allow_nan=False)
                f.write("\n")
            os.replace(temp, path)
        finally:
            if os.path.exists(temp):
                os.unlink(temp)
        return {"name": name, "snapshot": snapshot}

    def load(self, name):
        row = read_document(self.path(name))
        if row.get("name") != name or not isinstance(row.get("snapshot"), dict):
            raise ValueError("Invalid model preset")
        return row["snapshot"]

    def list(self):
        return [p.stem for p in sorted(self.root.glob("*.json")) if IDENTIFIER.fullmatch(p.stem)]

    def delete(self, name):
        self.path(name).unlink()


def execution_key(model):
    return canonical([model[k] for k in ("role", "model_id", "revision", "launch_sha256")])


def model_for_phase(snapshot, phase):
    if phase == "prepare":
        phase = "asr"
    if phase == "export":
        phase = "titles"
    role = PHASE_ROLE.get(phase)
    if not role:
        return None
    return snapshot.get("stages", {}).get(phase, snapshot["models"][role])


def verify_task_weights(snapshot, options, correction_mode):
    phases = ["asr", "plan"]
    if correction_mode != "off":
        phases.extend(("glossary", "correction"))
    if not options.get("no_descriptions") and (not options["timestamps_only"] or options["descriptions"]):
        phases.append("describe")
    if not options["timestamps_only"] and not options.get("no_titles"):
        phases.append("titles")
    for phase in phases:
        model = model_for_phase(snapshot, phase)
        if model["weight_verification"] != "verified":
            raise ValueError(f"{phase}: configure weight SHA-256 pins for model {model['id']} on the host")


def phase_snapshot(snapshot, phase):
    model = model_for_phase(snapshot, phase)
    models = dict(snapshot["models"])
    if model:
        models[model["role"]] = model
    return {"format": 1, "models": models}


def phase_order(tasks, phase):
    role = PHASE_ROLE.get(phase)
    if not role:
        return list(tasks)
    # Python's stable sort retains input order within a compatible model group.
    def group_key(task):
        if not task.get("model_snapshot"):
            return ""
        model = model_for_phase(task["model_snapshot"], phase)
        return execution_key(model) + canonical(model.get("application_parameters", {}))
    return sorted(tasks, key=group_key)


def preview_plan(tasks, mode, phase_decision):
    rows, loads = [], []
    active = None
    for phase in PHASES:
        for task in phase_order(tasks, phase):
            decision = phase_decision(task, phase)
            role = PHASE_ROLE.get(phase) if decision == "model" else None
            model = model_for_phase(task["model_snapshot"], phase) if role else None
            if phase == "export":
                active = None
            if model:
                key = execution_key(model)
                if key != active:
                    loads.append({"phase": phase, "role": role, "id": model["id"],
                                  "revision": model["revision"], "parameters": model["parameters"]})
                    active = key
            rows.append({"task_id": task["id"], "phase": phase, "action": decision,
                         "role": role, "model": model})
    return {"mode": mode, "tasks": [{"id": t["id"], "source": t["source"],
            "models": t["model_snapshot"]["models"], "stages": t["model_snapshot"].get("stages", {})} for t in tasks],
            "phases": rows, "model_load_order": loads,
            "note": "Cache and speech-dependent actions are reevaluated during execution."}


def preview_template(snapshot, mode, options, correction_mode):
    verify_task_weights(snapshot, options, correction_mode)
    def decision(task, phase):
        if phase == "glossary" and correction_mode == "off":
            return "local"
        if phase == "correction" and correction_mode == "off":
            return "local"
        if phase == "describe" and (options.get("no_descriptions") or
                                    options["timestamps_only"] and not options["descriptions"]):
            return "local"
        if phase == "titles" and (options["timestamps_only"] or options.get("no_titles")):
            return "local"
        return "model" if phase in PHASE_ROLE else "local"
    result = preview_plan([{"id": "template", "source": None, "model_snapshot": snapshot}], mode, decision)
    result["note"] = "Template preview. Media type, cache and speech-dependent actions are checked at execution."
    return result
