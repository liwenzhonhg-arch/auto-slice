"""Linux process identity and resource measurements for owned processes."""
import os
from pathlib import Path


def boot_id():
    return Path("/proc/sys/kernel/random/boot_id").read_text().strip()


def process_info(pid):
    """Return stable identity and counters, or None if the process has exited."""
    try:
        root = Path("/proc") / str(int(pid))
        data = (root / "stat").read_text()
        fields = data.rsplit(")", 1)[1].split()
        return {"pid": int(pid), "state": fields[0], "group": int(fields[2]),
                "session": int(fields[3]), "ticks": int(fields[11]) + int(fields[12]),
                "start": int(fields[19]), "uid": root.stat().st_uid,
                "rss": max(0, int(fields[21])) * os.sysconf("SC_PAGE_SIZE")}
    except (OSError, ValueError, IndexError):
        return None


def group_processes(group):
    if os.name != "posix" or not Path("/proc").is_dir():
        return []
    result = []
    for entry in Path("/proc").iterdir():
        if entry.name.isdigit():
            info = process_info(int(entry.name))
            if info and info["group"] == group and info["session"] == group and info["state"] != "Z":
                result.append(info)
    return result


def fingerprint(pid):
    info = process_info(pid)
    if not info:
        raise RuntimeError("Cannot identify the process")
    return {k: info[k] for k in ("pid", "group", "session", "start", "uid")} | {"boot_id": boot_id()}


def same_process(saved):
    if not isinstance(saved, dict):
        return False
    try:
        return fingerprint(saved["pid"]) == saved
    except (OSError, KeyError, RuntimeError, ValueError):
        return False


def group_usage(group):
    members = group_processes(group)
    if not members:
        return None
    return {"rss_bytes": sum(p["rss"] for p in members),
            "cpu_seconds": sum(p["ticks"] for p in members) / os.sysconf("SC_CLK_TCK")}


def member_identities(members):
    return {(p["pid"], p["start"], p["uid"]) for p in members}


def verified_members(members, known, uid):
    return all(p["uid"] == uid and (p["pid"], p["start"], p["uid"]) in known for p in members)


def external_processes(names, owned_group=None):
    """Find configured serving executables. Never send signals to these processes."""
    found = []
    wanted = {n.casefold() for n in names}
    if isinstance(owned_group, (set, list, tuple)):
        owned_groups = set(owned_group)
    else:
        owned_groups = {owned_group} if owned_group else set()
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit() or int(entry.name) == os.getpid():
            continue
        info = process_info(int(entry.name))
        if not info or info["state"] == "Z" or info["group"] in owned_groups:
            continue
        try:
            args = (entry / "cmdline").read_bytes().split(b"\0")
            args = [a.decode(errors="replace") for a in args if a]
        except OSError:
            continue
        executable_names = {Path(a).name.casefold() for a in args[:2]}
        if wanted & executable_names and "serve" in args[1:]:
            found.append({"pid": info["pid"], "name": next(iter(wanted & executable_names))})
    return found
