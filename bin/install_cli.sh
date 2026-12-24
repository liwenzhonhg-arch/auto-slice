#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd -- "$(dirname -- "$(readlink -f -- "$0")")/.." && pwd)"
if [[ -n "${AUTOSLICE_IN_CONTAINER+x}" ]]; then
  in_container="$AUTOSLICE_IN_CONTAINER"
elif [[ -e /.dockerenv || -e /run/.containerenv ]]; then
  in_container=1
else
  in_container=0
fi

if [[ "$(id -u)" == 0 ]]; then
  if [[ "$in_container" != 1 ]]; then
    echo "为避免修改宿主机系统目录，请在宿主机普通用户下安装用户入口。" >&2
    exit 1
  fi
  target=/usr/local/bin/autoslice
else
  target="${HOME:?HOME is required}/.local/bin/autoslice"
  mkdir -p -- "$(dirname -- "$target")"
fi

if [[ -e "$target" || -L "$target" ]]; then
  if [[ -L "$target" && "$(readlink -f -- "$target" 2>/dev/null || true)" == "$ROOT/bin/autoslice" ]]; then
    echo "autoslice 已安装：$target"
    exit 0
  fi
  echo "目标已存在且不是当前项目入口，未覆盖：$target" >&2
  exit 1
fi

ln -s -- "$ROOT/bin/autoslice" "$target"
if [[ "$(id -u)" != 0 ]]; then
  user_bin="$(dirname -- "$target")"
  case ":${PATH}:" in
    *":${user_bin}:"*) ;;
    *)
      profile="${HOME:?HOME is required}/.profile"
      marker='# Auto-Slice user command path'
      if [[ ! -f "$profile" ]] || ! grep -Fq -- "$marker" "$profile"; then
        {
          printf '\n%s\n' "$marker"
          printf 'case ":$PATH:" in *":$HOME/.local/bin:"*) ;; *) export PATH="$HOME/.local/bin:$PATH" ;; esac\n'
        } >> "$profile"
      fi
      ;;
  esac
fi
echo "已安装：$target"
echo "首次安装已完成；重新打开 shell 后可在任意目录输入 autoslice。"
