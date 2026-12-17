"""统一配置。所有路径/模型名都从这里取；同目录的 config.json 可以覆盖默认值（换电脑时只改它）。
config.json 示例（只写需要改的项）：
{
  "asr_python": "D:\\\\智能切片\\\\runtime\\\\python\\\\python.exe",
  "asr_model_dir": "D:\\\\智能切片\\\\models\\\\Qwen3-ASR-1.7B",
  "ollama_exe": "D:\\\\ollama\\\\ollama.exe",
  "ollama_models": "D:\\\\ollama"
}
"""
import json
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent

DEFAULTS = {
    # 装了 Qwen3-ASR 的 Python（里面要有 torch 和 qwen_asr）。留空=按下面顺序自动找
    "asr_python": "",
    "asr_model_dir": "",
    "ollama_exe": "",
    "ollama_models": "",
    "ollama_url": "http://localhost:11434",
    "llm_model": "qwen3:8b",
    "emb_model": "qwen3-embedding:0.6b",
    # 语音识别跑在哪：auto = 有 NVIDIA 显卡用显卡，没有就用 CPU；也可写 cuda:0 / cpu
    "asr_device": "auto",
    # 精度：auto = 显卡用 bfloat16，CPU 用 float32；也可写 bfloat16 / float16 / float32
    "asr_dtype": "auto",
    "asr_batch": 2,
}

_cfg = dict(DEFAULTS)
_f = HERE / "config.json"
if _f.exists():
    _cfg.update(json.loads(_f.read_text(encoding="utf-8")))

# 开发机上的位置，作为最后的兜底（交付时靠 config.json 或 runtime 目录）
_DEV_ASR = Path(r"D:\gongzuomudu\muduyiliao\asr-eval")


def _first(paths):
    for p in paths:
        if p and Path(p).exists():
            return Path(p)
    return None


def asr_python():
    return _first([_cfg["asr_python"], ROOT / "runtime" / "python" / "python.exe",
                   ROOT / "runtime" / "venv" / "Scripts" / "python.exe",
                   ROOT / "runtime" / "venv" / "bin" / "python",          # Linux：install_linux.sh 建的环境
                   ROOT / ".venv" / "bin" / "python",
                   _DEV_ASR / ".venv" / "Scripts" / "python.exe"])


def asr_model_dir():
    return _first([_cfg["asr_model_dir"], ROOT / "models" / "Qwen3-ASR-1.7B",
                   _DEV_ASR / "models" / "Qwen3-ASR-1.7B"])


def ollama_exe():
    import os, shutil
    cands = [_cfg["ollama_exe"], shutil.which("ollama"), "/usr/local/bin/ollama", "/usr/bin/ollama",
             os.path.expandvars(r"%LOCALAPPDATA%\Programs\Ollama\ollama.exe"), r"D:\ollama\ollama.exe",
             r"C:\Program Files\Ollama\ollama.exe"]
    return _first(cands)


def asr_settings():
    """返回 (device, dtype名, batch)。auto 在这里解析，需要 torch，只在装了 torch 的识别环境里调用。"""
    import torch
    dev = _cfg["asr_device"]
    if dev == "auto":
        dev = "cuda:0" if torch.cuda.is_available() else "cpu"
    dt = _cfg["asr_dtype"]
    if dt == "auto":
        dt = "bfloat16" if dev.startswith("cuda") else "float32"
    return dev, dt, int(_cfg["asr_batch"])


def ollama_models_candidates():
    """可能放模型的目录：配置 > 环境变量 > ollama.exe 所在目录 > 默认 ~/.ollama/models。
    只有里面真有 manifests/registry.ollama.ai/library 的才算数。"""
    import os
    exe = ollama_exe()
    c = [_cfg["ollama_models"], os.environ.get("OLLAMA_MODELS"), str(exe.parent) if exe else "",
         str(Path.home() / ".ollama" / "models")]
    out = []
    for p in c:
        if p and (Path(p) / "manifests" / "registry.ollama.ai" / "library").exists() and p not in out:
            out.append(p)
    return out


LLM_MODEL, EMB_MODEL, OLLAMA_URL = _cfg["llm_model"], _cfg["emb_model"], _cfg["ollama_url"]
