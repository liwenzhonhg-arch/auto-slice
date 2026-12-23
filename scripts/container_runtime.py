"""Prepare a narrowly scoped container runtime and exec as an ordinary user."""
import argparse
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PROTECTED = {Path(p) for p in ("/", "/etc", "/usr", "/var", "/var/lib", "/var/log",
                               "/home", "/root", "/workspace", "/tmp", "/opt", "/run")}
PROTECTED.update((ROOT, *ROOT.parents))


def in_container():
    value = os.environ.get("AUTOSLICE_IN_CONTAINER")
    if value is not None:
        return value == "1"
    return Path("/.dockerenv").exists() or Path("/run/.containerenv").exists()


def account(name, create=True):
    import pwd
    if not re.fullmatch(r"[a-z_][a-z0-9_-]{0,31}", name) or name == "root":
        raise ValueError("Invalid Auto-Slice service user")
    try:
        entry = pwd.getpwnam(name)
    except KeyError:
        if not create:
            raise ValueError("Auto-Slice service user does not exist: " + name) from None
        useradd = shutil.which("useradd") or ("/usr/sbin/useradd" if Path("/usr/sbin/useradd").is_file() else None)
        if not useradd:
            raise RuntimeError("useradd is required in the container (Debian package: passwd)") from None
        result = subprocess.run([useradd, "--system", "--user-group", "--no-create-home",
                                 "--home-dir", "/nonexistent", "--shell", "/usr/sbin/nologin", name],
                                capture_output=True, text=True)
        try:
            entry = pwd.getpwnam(name)
        except KeyError:
            raise RuntimeError("Cannot create service user: " + result.stderr.strip()) from None
    if entry.pw_uid == 0 or entry.pw_gid == 0:
        raise ValueError("The service user must have a non-root UID and GID")
    return entry


def safe_directory(value, entry, private=False):
    path = Path(value).expanduser()
    if not path.is_absolute() or path in PROTECTED or path.resolve() != path:
        raise ValueError("Use an absolute, non-symlink dedicated directory: " + str(path))
    if path.exists() and (not path.is_dir() or path.stat().st_uid not in (0, entry.pw_uid)):
        raise ValueError("Directory is not owned by root or the service user: " + str(path))
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    current = path.stat()
    if current.st_uid != entry.pw_uid or current.st_gid != entry.pw_gid:
        os.chown(path, entry.pw_uid, entry.pw_gid)
    mode = stat.S_IMODE(current.st_mode)
    permissions = 0o700 if private else (mode | 0o700) & ~0o002
    if permissions != mode:
        os.chmod(path, permissions)
    return path


def readable_as(path, entry):
    pid = os.fork()
    if pid == 0:
        try:
            os.setgroups([])
            os.setgid(entry.pw_gid)
            os.setuid(entry.pw_uid)
            os._exit(0 if os.access(path, os.R_OK) else 1)
        except OSError:
            os._exit(1)
    _, status = os.waitpid(pid, 0)
    return os.waitstatus_to_exitcode(status) == 0


def private_copy(source, destination, entry):
    source = Path(source)
    if not source.is_file() or source.stat().st_size > 1024 * 1024:
        raise ValueError("Invalid private configuration file: " + str(source))
    safe_directory(destination.parent, entry, private=True)
    fd, tmp = tempfile.mkstemp(dir=destination.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(source.read_bytes())
            stream.flush()
            os.fchown(stream.fileno(), entry.pw_uid, entry.pw_gid)
            os.fchmod(stream.fileno(), 0o600)
        os.replace(tmp, destination)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    return destination


def configured_path(value):
    path = Path(value).expanduser()
    return Path(os.path.abspath(path if path.is_absolute() else ROOT / path))


def prepare_environment(purpose, entry, existing=False):
    env = dict(os.environ)
    base = Path(env.get("AUTOSLICE_CONTAINER_STATE", "/var/lib/auto-slice-v4"))
    if existing:
        if not base.is_dir():
            raise ValueError("Container runtime state does not exist: " + str(base))
    else:
        safe_directory(base, entry, private=True)
    home = base / "home"
    if not existing:
        for path in (home, base / "tmp"):
            safe_directory(path, entry, private=True)
    if purpose in ("demo", "test"):
        # Tests must never inherit production endpoints, tokens or output paths.
        for key in list(env):
            keep = key == "AUTOSLICE_PYTHON" or (purpose == "test" and key == "AUTOSLICE_TEST_V3_ROOT")
            if not keep and key.startswith(("FLASHRT_", "AUTOSLICE_", "SMARTSLICE_")):
                del env[key]
    elif purpose == "cli":
        cli = base / "cli"
        if not existing:
            safe_directory(cli, entry, private=True)
            safe_directory(base / "presets", entry, private=True)
        env.setdefault("AUTOSLICE_CLI_CONFIG", str(cli / "config.json"))
        env.setdefault("AUTOSLICE_CLI_STATE", str(cli / "runs"))
        env.setdefault("AUTOSLICE_PRESET_DIR", str(base / "presets"))
        if not existing and env.get("AUTOSLICE_MANAGER_TOKEN_FILE"):
            token = Path(env["AUTOSLICE_MANAGER_TOKEN_FILE"]).expanduser().absolute()
            if not readable_as(token, entry):
                env["AUTOSLICE_MANAGER_TOKEN_FILE"] = str(private_copy(token, base / "private/manager.token", entry))
    else:
        env.setdefault("AUTOSLICE_GUI_STATE", str(base / "gui"))
        env.setdefault("AUTOSLICE_PRESET_DIR", str(base / "presets"))
        if not existing:
            config_path = Path(env.get("FLASHRT_CONFIG", ROOT / "code/config.json")).expanduser().absolute()
            config = json.loads(config_path.read_text(encoding="utf-8")) if config_path.exists() else {}
            if env.get("FLASHRT_CONFIG") and not config_path.is_file():
                raise ValueError("FLASHRT_CONFIG does not exist: " + str(config_path))
            if not isinstance(config, dict):
                raise ValueError("Web configuration must be a JSON object")
            if "FLASHRT_CONFIG" in env:
                env["FLASHRT_CONFIG"] = str(config_path)
            data = configured_path(env.get("FLASHRT_DATA_DIR") or env.get("SMARTSLICE_DATA")
                                   or config.get("data_dir") or base / "data")
            logs = configured_path(env.get("FLASHRT_LOG_DIR") or config.get("log_dir") or base / "logs")
            env["FLASHRT_DATA_DIR"], env["FLASHRT_LOG_DIR"] = str(data), str(logs)
            if "SMARTSLICE_DATA" in env:
                env["SMARTSLICE_DATA"] = str(data)
            for path in (data, logs):
                safe_directory(path, entry)
            for path in (Path(env["AUTOSLICE_GUI_STATE"]), Path(env["AUTOSLICE_PRESET_DIR"])):
                safe_directory(path, entry, private=True)
            if config_path.is_file() and not readable_as(config_path, entry):
                env["FLASHRT_CONFIG"] = str(private_copy(config_path, base / "private/web.json", entry))
            if env.get("AUTOSLICE_MANAGER_TOKEN_FILE"):
                token = Path(env["AUTOSLICE_MANAGER_TOKEN_FILE"]).expanduser().absolute()
                if not readable_as(token, entry):
                    env["AUTOSLICE_MANAGER_TOKEN_FILE"] = str(private_copy(token, base / "private/manager.token", entry))
    env.update(HOME=str(home), USER=entry.pw_name, LOGNAME=entry.pw_name, TMPDIR=str(base / "tmp"),
               PYTHONDONTWRITEBYTECODE="1", PYTHONNOUSERSITE="1", AUTOSLICE_IN_CONTAINER="1")
    if purpose == "production":
        # The root launcher has already exported this file's settings.
        env["AUTOSLICE_GUI_ENV"] = "/dev/null"
    return env


def run_as_container_user(purpose, command, existing=False):
    if os.geteuid() != 0:
        os.execvpe(command[0], command, os.environ.copy())
    if not in_container():
        raise RuntimeError("Refusing root startup outside a detected container; run as an ordinary user")
    entry = account(os.environ.get("AUTOSLICE_RUN_USER", "autoslice"), create=not existing)
    env = prepare_environment(purpose, entry, existing)
    os.setgroups([])
    os.setgid(entry.pw_gid)
    os.setuid(entry.pw_uid)
    os.umask(0o077)
    os.execvpe(command[0], command, env)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--purpose", choices=("production", "cli", "demo", "test"), required=True)
    parser.add_argument("--existing", action="store_true")
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not command:
        parser.error("A command is required")
    try:
        run_as_container_user(args.purpose, command, args.existing)
    except (OSError, ValueError, RuntimeError) as exc:
        parser.exit(1, "Auto-Slice container startup: " + str(exc) + "\n")


if __name__ == "__main__":
    main()
