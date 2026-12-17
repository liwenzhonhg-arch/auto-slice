#!/usr/bin/env bash
# 智能切片 Linux 安装脚本（Ubuntu / Debian 系；x86_64 或 riscv64）。用法：  bash install_linux.sh
# 全程不会修改系统其他软件，Python 环境建在  runtime/venv ，模型放在 models/ 。
# 联网才能装依赖和下模型；不能联网的机器，请看 README_LINUX.md 的“离线安装”。
set -euo pipefail
cd "$(dirname "$0")"
ROOT="$(pwd)"
ARCH="$(uname -m)"
echo "== 系统：$(. /etc/os-release && echo "$PRETTY_NAME")，架构：$ARCH"

SUDO=""; [ "$(id -u)" -ne 0 ] && SUDO="sudo"
echo "== 1/6 系统软件（ffmpeg、Python、中文字体）"
$SUDO apt-get update -y
$SUDO apt-get install -y ffmpeg python3 python3-venv python3-pip curl fonts-noto-cjk
ffmpeg -hide_banner -filters 2>/dev/null | grep -qw ass || echo "!! 你的 ffmpeg 没有 ass 滤镜（libass），竖屏成片的字幕会失败，请换带 libass 的 ffmpeg。"

echo "== 2/6 Python 环境（runtime/venv）"
[ -d runtime/venv ] || python3 -m venv runtime/venv
PY="$ROOT/runtime/venv/bin/python"
"$PY" -m pip install -q --upgrade pip wheel

echo "== 3/6 PyTorch"
if "$PY" -c "import torch" 2>/dev/null; then
  echo "已经有 torch，跳过。"
elif [ "$ARCH" = "x86_64" ]; then
  # NVIDIA 显卡：默认版本自带 CUDA；纯 CPU 机器可设 TORCH_CPU=1
  if [ "${TORCH_CPU:-0}" = "1" ]; then "$PY" -m pip install torch --index-url https://download.pytorch.org/whl/cpu
  else "$PY" -m pip install torch; fi
else
  echo "!! 架构 $ARCH 没有官方 PyTorch 安装包。"
  echo "   请先按硬件厂商（如进迭时空）提供的方法，把 torch 装进 $ROOT/runtime/venv ，再重新运行本脚本。"
  echo "   例如： $PY -m pip install /path/to/torch-xxx-linux_riscv64.whl"
  exit 2
fi

echo "== 4/6 其余 Python 依赖"
"$PY" -m pip install -r requirements.txt

echo "== 5/6 Ollama 和分章模型"
if ! command -v ollama >/dev/null; then
  if [ "$ARCH" = "x86_64" ]; then curl -fsSL https://ollama.com/install.sh | sh
  else echo "!! 请按厂商提供的方法安装 Ollama（RISC-V 用 spacemit-ollama），装好后再重新运行本脚本。"; exit 2; fi
fi
(pgrep -x ollama >/dev/null || systemctl is-active --quiet ollama) || { nohup ollama serve >/tmp/ollama.log 2>&1 & sleep 5; }
ollama pull qwen3:8b
ollama pull qwen3-embedding:0.6b

echo "== 6/6 语音识别模型 Qwen3-ASR-1.7B"
if [ ! -f models/Qwen3-ASR-1.7B/config.json ]; then
  mkdir -p models
  "$PY" -m pip install -q modelscope
  "$PY" -c "from modelscope import snapshot_download; snapshot_download('Qwen/Qwen3-ASR-1.7B', local_dir='$ROOT/models/Qwen3-ASR-1.7B')" \
    || { echo "!! 下载失败。请把模型文件夹手动放到 $ROOT/models/Qwen3-ASR-1.7B"; exit 3; }
fi

CFG=code/config.json
if [ ! -f "$CFG" ]; then
  KEY="$(python3 -c 'import secrets;print(secrets.token_urlsafe(24))')"
  cat > "$CFG" <<JSON
{
  "api_keys": ["$KEY"],
  "host": "0.0.0.0",
  "port": 8000,
  "data_dir": "$ROOT/data"
}
JSON
  chmod 600 "$CFG"
  echo "== 已生成 API Key：$KEY （保存在 $CFG ，调用接口时放在请求头 Authorization: Bearer $KEY）"
fi

echo
echo "安装完成。检查环境：  $PY code/envcheck.py"
echo "前台试运行：        $PY code/service.py     （浏览器打开 http://服务器:8000/docs）"
echo "开机自启：          bash install_service.sh"
