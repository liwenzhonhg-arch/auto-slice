"""Stage-based V4 scheduler. V3 remains the owner of business processing."""
import argparse
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
from collections import deque
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit

from .client import ManagerClient, ManagerClientError
from .plans import (PHASES, PresetStore, execution_key, model_for_phase, phase_order, phase_snapshot,
                    preview_plan, read_document, resolve_document, verify_task_weights)
from .processes import (fingerprint, group_processes, group_usage, member_identities,
                        process_info, same_process, verified_members)

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "code"))
from state import digest_data, write_json
from glossary_cache import identity as glossary_identity
from source_identity import check_snapshot, file_snapshot

STOP = threading.Event()


def read(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def recover_child(path):
    """Stop an orphaned, fingerprinted V4 child before recovering its output lock."""
    if sys.platform != "linux" or not path.is_file():
        return False
    try:
        saved = read(path)
        owner, child = saved["owner"], saved["child"]
        info = process_info(owner["pid"])
        if info and info["state"] != "Z" and same_process(owner):
            return False
        if (not same_process(child) or child["uid"] != os.getuid()
                or child["group"] != child["pid"] or child["session"] != child["pid"]):
            return False
        group = child["pid"]
        members = group_processes(group)
        if any(p["uid"] != os.getuid() for p in members):
            raise RuntimeError("Cannot verify the orphaned V4 process group")
        known = member_identities(members)
        os.killpg(group, signal.SIGTERM)
        until = time.monotonic() + 10
        while group_processes(group) and time.monotonic() < until:
            time.sleep(.05)
        remaining = group_processes(group)
        if remaining:
            if not verified_members(remaining, known, os.getuid()):
                raise RuntimeError("Cannot verify the remaining V4 process group")
            os.killpg(group, signal.SIGKILL)
            until = time.monotonic() + 5
            while group_processes(group) and time.monotonic() < until:
                time.sleep(.05)
        if group_processes(group):
            raise RuntimeError("Orphaned V4 process group did not exit")
        path.unlink(missing_ok=True)
        return True
    except ProcessLookupError:
        path.unlink(missing_ok=True)
        return True
    except (OSError, KeyError, ValueError):
        return False


class DirectoryLock:
    def __init__(self, path):
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.path = path
        self.file = path.open("a+b")

    def __enter__(self):
        if os.name == "posix":
            import fcntl
            try:
                fcntl.flock(self.file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                if recover_child(self.path.parent / "active_child.json"):
                    try:
                        fcntl.flock(self.file, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        self.file.close()
                        raise RuntimeError("Another scheduler is using this output root")
                else:
                    self.file.close()
                    raise RuntimeError("Another scheduler is using this output root")
            active = self.path.parent / "active_child.json"
            try:
                if active.exists() and not recover_child(active):
                    child = read(active)["child"]
                    if group_processes(child["pid"]):
                        raise RuntimeError("Cannot verify a remaining V4 process group")
                    active.unlink(missing_ok=True)
            except BaseException:
                self.file.close()
                raise
        else:
            import msvcrt
            self.file.seek(0)
            if not self.file.read(1):
                self.file.write(b"0")
                self.file.flush()
            self.file.seek(0)
            try:
                msvcrt.locking(self.file.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                self.file.close()
                raise RuntimeError("Another scheduler is using this output root")
        return self

    def __exit__(self, *args):
        self.file.close()


def task_path(meta, tid):
    return meta / "tasks" / (tid + ".json")


def cancel_path(meta, tid):
    return meta / "cancel" / tid


def valid_id(value):
    if not re.fullmatch(r"[0-9a-f]{20}", value):
        raise ValueError("Task and batch IDs must contain 20 hexadecimal characters")
    return value


def safe_stem(path):
    return re.sub(r"[^\w.-]+", "_", path.stem, flags=re.UNICODE).strip("._")[:60] or "media"


def configure_models(client, info):
    import config as app_config
    for role, model in info["models"].items():
        prefix = "FLASHRT_" + role.upper() + "_"
        endpoint = client.url + "/" + role
        os.environ[prefix + "BASE_URL"] = endpoint
        app_config._cfg[role + "_base_url"] = endpoint
        os.environ[prefix + "MODEL"] = model["model_id"]
        os.environ[prefix + "BUNDLE"] = model["revision"]
        os.environ[prefix + "LAUNCH_SHA256"] = model["launch_sha256"]
    timeout = sum(info["timeouts"][k] for k in ("request_timeout", "drain_seconds", "stop_timeout", "kill_timeout")) + 30
    client.release_timeout = timeout
    os.environ["FLASHRT_REQUEST_TIMEOUT"] = str(int(timeout))
    host = urlsplit(client.url).hostname
    os.environ["NO_PROXY"] = ",".join(filter(None, [os.environ.get("NO_PROXY", ""), host, "127.0.0.1", "localhost"]))
    return int(timeout)


@contextmanager
def task_models(config, snapshot, phase=None):
    prior = dict(config._cfg)
    def apply(model):
        role = model["role"]
        config._cfg[role + "_model"] = model["model_id"]
        config._cfg[role + "_bundle"] = model["revision"]
        config._cfg[role + "_launch_sha256"] = model["launch_sha256"]
        config._cfg.update(model.get("application_parameters", {}))
    try:
        for model in snapshot["models"].values():
            apply(model)
        if config._cfg["llm_max_tokens"] >= config._cfg["llm_context_limit"]:
            raise ValueError("LLM max tokens must be below its context limit")
        if config._cfg["asr_max_segment"] < config._cfg["asr_min_segment"]:
            raise ValueError("Invalid ASR segment limits")
        for model in snapshot.get("stages", {}).values():
            values = dict(config._cfg, **model.get("application_parameters", {}))
            if values["llm_max_tokens"] >= values["llm_context_limit"]:
                raise ValueError("Invalid stage LLM context limit")
            if values["asr_max_segment"] < values["asr_min_segment"]:
                raise ValueError("Invalid stage ASR segment limits")
        if phase:
            model = model_for_phase(snapshot, phase)
            if model:
                apply(model)
        yield
    finally:
        config._cfg.clear()
        config._cfg.update(prior)


def normalize(source, explicit_out, args, run, config, default_snapshot, resolve_models):
    job = {}
    source = Path(source).expanduser().resolve()
    if source.suffix.lower() == ".json" and source.is_file():
        job = read(source)
        source = Path(job["video"]).expanduser().resolve()
    if "model_config" in job and "model_snapshot" in job:
        raise ValueError("Specify model_config or model_snapshot, not both")
    explicit_models = bool("model_config" in job or "model_snapshot" in job or args.model_config or args.preset)
    if "model_config" in job:
        snapshot_models = resolve_models(job["model_config"])
    elif "model_snapshot" in job:
        snapshot_models = resolve_models(job["model_snapshot"])
    else:
        snapshot_models = default_snapshot
    if not source.is_file():
        raise ValueError("Input file does not exist")
    target = run.resolve_target(job, args.target_min, args.target_max, args.semantic_only)
    mode = ("semantic" if args.semantic_only or target is None else
            args.chapter_mode or job.get("chapter_mode") or config._cfg["chapter_mode"])
    if mode == "semantic":
        target = None
    if mode not in ("balanced", "strict", "semantic"):
        raise ValueError("Invalid chapter mode")
    snapshot = file_snapshot(source)
    detected = run.media_type(source)
    options = {"timestamps_only": bool(args.timestamps_only or job.get("timestamps_only") or detected == "audio"),
               "descriptions": bool(args.descriptions or job.get("descriptions")),
               "subtitles": not (args.no_subtitles or job.get("no_subtitles", False)),
               "source_name": job.get("source_name") or source.name, "source_id": job.get("source_id") or None}
    for key in ("no_descriptions", "no_titles"):
        if key in job and type(job[key]) is not bool:
            raise ValueError(key + " must be boolean")
        if job.get(key):
            options[key] = True
    verify_task_weights(snapshot_models, options, config._cfg["correction_mode"])
    out = explicit_out or job.get("out")
    out = Path(out).expanduser().resolve() if out else None
    with task_models(config, snapshot_models):
        identity = run.identity(source, target, mode, options, model_snapshot=snapshot_models)
    check_snapshot(source, snapshot)
    task_identity = {"source": str(source), "identity": identity, "output": str(out) if out else None}
    if explicit_models:
        task_identity["model_snapshot"] = snapshot_models
    tid = digest_data(task_identity)[:20]
    spec = {"id": tid, "source": str(source), "out": str(out) if out else None,
            "source_snapshot": snapshot, "video_sha256": identity["video_sha256"],
            "media_type": detected,
            "identity_sha256": digest_data(identity), "target": target, "chapter_mode": mode,
            "timestamps_only": options["timestamps_only"], "descriptions": options["descriptions"],
            "no_subtitles": not options["subtitles"], "source_name": options["source_name"],
            "source_id": options["source_id"], "model_snapshot": snapshot_models}
    spec.update({key: True for key in ("no_descriptions", "no_titles") if options.get(key)})
    if job.get("reuse_partial_asr_from"):
        value = job["reuse_partial_asr_from"]
        if not isinstance(value, str) or not Path(value).is_absolute():
            raise ValueError("Partial ASR source must be an absolute output path")
        spec["reuse_partial_asr_from"] = value
    return spec


def job_file(task, meta):
    path = meta / "jobs" / (task["id"] + ".json")
    job = {"video": task["source"], "out": task["out"], "target": task["target"],
                      "source_snapshot": task["source_snapshot"], "video_sha256": task["video_sha256"],
                      "media_type": task["media_type"],
                      "chapter_mode": task["chapter_mode"], "timestamps_only": task["timestamps_only"],
                      "descriptions": task["descriptions"], "no_subtitles": task["no_subtitles"],
                      "source_name": task["source_name"], "source_id": task["source_id"],
           "model_snapshot": task["model_snapshot"]}
    job.update({key: True for key in ("no_descriptions", "no_titles") if task.get(key)})
    if task.get("reuse_partial_asr_from"):
        job["reuse_partial_asr_from"] = task["reuse_partial_asr_from"]
    write_json(path, job)
    return path


def work_dir(task):
    return Path(task["out"]) / "_中间文件"


def completed_valid(task, run):
    out, work = Path(task["out"]), work_dir(task)
    try:
        state = read(work / "job_state.json")
        if state.get("status") != "done" or digest_data(state["identity"]) != task["identity_sha256"]:
            return False
        return all(run.valid_stage(work, n, Path(task["source"]), out) for n in range(1, 6))
    except (OSError, ValueError, KeyError):
        return False


def valid_glossary(path, task, config):
    try:
        value = read(path / "glossary.json")
        model = model_for_phase(task["model_snapshot"], "glossary")
        expected = glossary_identity(path, model)
        stored = read(path / "glossary_identity.json")
        return (stored == expected
                and isinstance(value.get("topic"), str) and bool(value["topic"].strip())
                and isinstance(value.get("terms"), list)
                and all(isinstance(term, str) and term.strip() for term in value["terms"]))
    except (OSError, ValueError, KeyError, AttributeError):
        return False


def needed_role(task, phase, run, config):
    work, out, source = work_dir(task), Path(task["out"]), Path(task["source"])
    def valid(n):
        return run.valid_stage(work, n, source, out)
    def nonempty(name):
        p = work / name
        return p.is_file() and p.stat().st_size > 0
    if phase == "asr" and not valid(1):
        return "asr"
    if (phase == "glossary" and not valid_glossary(work, task, config) and nonempty("body.jsonl")
            and config._cfg["correction_mode"] != "off"):
        return "llm"
    if phase == "correction" and not valid(3) and nonempty("body.jsonl") and config._cfg["correction_mode"] != "off":
        return "llm"
    if phase == "plan" and not run.valid_plan(work) and nonempty("body_fixed.jsonl"):
        from cache_v4 import verified_embedding
        if not verified_embedding(work):
            return "embedding"
    if phase == "describe" and not task.get("no_descriptions") and not valid(4) and nonempty("body_fixed.jsonl") and (
            not task["timestamps_only"] or task["descriptions"]):
        return "llm"
    if phase == "titles" and not task["timestamps_only"] and not task.get("no_titles"):
        from step5_export import safe
        chapters = read(work / "chapters.json")["chapters"]
        for c in chapters:
            stem = f"{c['idx']:02d}_{safe(c['title'])}"
            if not (out / stem / (stem + "_标题.txt")).exists():
                return "llm"
    return None


def preview_decision(task, phase, run, config):
    work, out, source = work_dir(task), Path(task["out"]), Path(task["source"])
    try:
        state = read(work / "job_state.json")
        same = digest_data(state["identity"]) == task["identity_sha256"]
    except (OSError, ValueError, KeyError):
        same = False
    def valid(n):
        return same and run.valid_stage(work, n, source, out)
    if phase == "prepare":
        return "cached" if valid(1) else "local"
    if phase == "asr":
        return "cached" if valid(1) else "model"
    if phase == "glossary":
        return "cached" if valid_glossary(work, task, config) or config._cfg["correction_mode"] == "off" else "model"
    if phase == "correction":
        if valid(3):
            return "cached"
        if config._cfg["correction_mode"] == "off":
            return "local"
        return "model"
    if phase == "plan":
        if same and run.valid_plan(work):
            return "cached"
        if same:
            from cache_v4 import verified_embedding
            if verified_embedding(work, rekey=False):
                return "local"
        return "model"
    if phase == "describe":
        if valid(4):
            return "cached"
        if task.get("no_descriptions"):
            return "local"
        return "model" if not task["timestamps_only"] or task["descriptions"] else "local"
    if phase == "titles":
        if task["timestamps_only"] or task.get("no_titles"):
            return "local"
        if same and (work / "chapters.json").is_file():
            try:
                return "cached" if needed_role(task, phase, run, config) is None else "model"
            except (OSError, ValueError, KeyError):
                pass
        return "model"
    return "cached" if valid(5) else "local"


def command_for(phase, jf, task):
    base = [sys.executable, str(ROOT / "code" / "run.py"), str(jf), "--scheduled"]
    flags = {
        "prepare": ["--prepare-only"],
        "asr": ["--from-stage", "1", "--stop-after", "2"],
        "correction": ["--from-stage", "3", "--stop-after", "3"],
        "plan": ["--from-stage", "4", "--stop-after", "4", "--chapter-phase", "plan"],
        "describe": ["--from-stage", "4", "--stop-after", "4", "--chapter-phase", "describe"],
        "export": ["--from-stage", "5", "--stop-after", "5"],
    }
    if phase == "titles":
        return [sys.executable, str(ROOT / "code" / "prepare_titles_v4.py"),
                str(work_dir(task)), task["out"]]
    if phase == "glossary":
        return [sys.executable, str(ROOT / "code" / "step3_correct.py"), str(work_dir(task)), "glossary"]
    if phase == "prepare" and task.get("reuse_from") and not (work_dir(task) / "job_state.json").exists():
        base += ["--reuse-from", task["reuse_from"]]
        if task.get("trust_legacy_runtime_config"):
            base += ["--trust-legacy-runtime-config"]
    if phase == "prepare" and task.get("reuse_partial_asr_from") and not (work_dir(task) / "job_state.json").exists():
        base += ["--reuse-partial-asr-from", task["reuse_partial_asr_from"]]
    return base + flags[phase]


def stop_child(proc):
    if proc.poll() is not None:
        return
    if sys.platform == "linux":
        ident = fingerprint(proc.pid)
        members = group_processes(proc.pid)
        if (ident["group"] != proc.pid or ident["session"] != proc.pid
                or ident["uid"] != os.getuid() or any(p["uid"] != os.getuid() for p in members)):
            raise RuntimeError("Cannot verify the V4 child process group")
        known = member_identities(members)
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            proc.wait()
            return
        until = time.monotonic() + 10
        while group_processes(proc.pid) and time.monotonic() < until:
            time.sleep(.05)
        remaining = group_processes(proc.pid)
        if remaining:
            if not verified_members(remaining, known, os.getuid()):
                raise RuntimeError("Cannot verify the remaining V4 process group")
            os.killpg(proc.pid, signal.SIGKILL)
            until = time.monotonic() + 5
            while group_processes(proc.pid) and time.monotonic() < until:
                time.sleep(.05)
            if group_processes(proc.pid):
                raise RuntimeError("V4 child process group did not exit")
        proc.wait()
        return
    if os.name == "posix":
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            return
    else:
        proc.terminate()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        if os.name == "posix":
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        else:
            proc.kill()
        proc.wait()


def output_progress(phase, line):
    labels = {"asr": "进度", "correction": "纠错进度", "describe": "章节进度",
              "titles": "标题进度", "export": "视频进度"}
    label = labels.get(phase)
    text = line.strip()
    if label:
        match = re.match(re.escape(label) + r"\s+(\d+)/(\d+)", text)
        if match:
            completed, total = map(int, match.groups())
            if 0 <= completed <= total and total:
                return {"event": "progress", "completed": completed, "total": total}
    if "已完成，跳过" in text:
        return {"event": "cache"}
    return None


def execute(command, env, logfile, cancelled, root_lock, active_path, on_output=None):
    logfile.parent.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()
    peak = cpu = None
    recent = deque(maxlen=60)
    try:
        import resource
        before = resource.getrusage(resource.RUSAGE_CHILDREN)
        child_cpu_start = before.ru_utime + before.ru_stime
    except ImportError:
        child_cpu_start = None
    with logfile.open("a", encoding="utf-8", buffering=1) as log:
        inherit_lock = (root_lock.file.fileno(),) if sys.platform == "linux" else ()
        opts = {"pass_fds": inherit_lock} if inherit_lock else {}
        proc = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                encoding="utf-8", errors="replace", env=env,
                                start_new_session=os.name == "posix", **opts)
        if sys.platform == "linux":
            try:
                write_json(active_path, {"owner": fingerprint(os.getpid()), "child": fingerprint(proc.pid)})
            except (OSError, RuntimeError):
                stop_child(proc)
                raise

        def copy_output():
            for line in proc.stdout:
                log.write(line)
                print(line, end="", flush=True)
                if line.strip():
                    recent.append(line.strip())
                if on_output:
                    try:
                        on_output(line)
                    except OSError:
                        pass

        reader = threading.Thread(target=copy_output, daemon=True)
        reader.start()
        try:
            while proc.poll() is None:
                if cancelled():
                    stop_child(proc)
                    return {"status": "cancelled", "seconds": time.monotonic()-started,
                            "peak_rss_bytes": peak, "cpu_seconds": cpu}
                if os.name == "posix":
                    usage = group_usage(proc.pid)
                    if usage:
                        peak = max(peak or 0, usage["rss_bytes"])
                        cpu = max(cpu or 0, usage["cpu_seconds"])
                time.sleep(.15)
            rc = proc.wait()
        finally:
            if proc.poll() is None:
                stop_child(proc)
            reader.join(timeout=10)
            proc.stdout.close()
            if sys.platform == "linux":
                active_path.unlink(missing_ok=True)
    if child_cpu_start is not None:
        after = resource.getrusage(resource.RUSAGE_CHILDREN)
        cpu = max(0, after.ru_utime + after.ru_stime - child_cpu_start)
    result = {"status": "done" if rc == 0 else "failed", "exit_code": rc,
              "seconds": time.monotonic()-started, "peak_rss_bytes": peak, "cpu_seconds": cpu}
    if rc:
        for line in reversed(recent):
            if (re.match(r"^(?:[\w.]+(?:Error|Exception):|错误：|失败：)", line)
                    and not re.search(r"Stage \S+ exited with code", line)):
                result["error"] = line[:500]
                break
    return result


class Scheduler:
    def __init__(self, meta, client, info, timeout, run, config, args, root_lock):
        self.root_lock = root_lock
        self.meta, self.client, self.info, self.timeout = meta, client, info, timeout
        self.run, self.config, self.args = run, config, args
        self.tasks = {}
        self.sessions = []
        self.leased = False
        self.bound = set()
        self.scope_tasks = {}

    def save(self, task):
        write_json(task_path(self.meta, task["id"]), task)

    def cancelled(self, task):
        return STOP.is_set() or cancel_path(self.meta, task["id"]).exists()

    def register(self, spec):
        path = task_path(self.meta, spec["id"])
        if path.exists():
            task = read(path)
            if task.get("identity_sha256") != spec.get("identity_sha256") or task.get("out") != spec.get("out"):
                raise ValueError("Stored task identity does not match")
            task["source_snapshot"] = spec["source_snapshot"]
            task["video_sha256"] = spec["video_sha256"]
            task["media_type"] = spec["media_type"]
            if task.get("model_snapshot", spec["model_snapshot"]) != spec["model_snapshot"]:
                raise ValueError("Stored model snapshot does not match")
            task["model_snapshot"] = spec["model_snapshot"]
        else:
            task = dict(spec, status="pending", phase_runs=[], retries=0, created_at=time.time())
        retry = task["id"] in self.args.retry
        if self.args.retry and not retry:
            self.tasks[task["id"]] = task
            self.save(task)
            return None
        if (retry or self.args.retry_failed and task["status"] == "failed"
                or self.args.retry_cancelled and task["status"] == "cancelled"):
            if task["status"] in ("failed", "cancelled", "running"):
                task["retries"] += 1
                task["status"] = "pending"
                cancel_path(self.meta, task["id"]).unlink(missing_ok=True)
        if task["status"] == "running":
            for row in task["phase_runs"]:
                if row.get("status") == "running":
                    row.update(status="interrupted", wall_seconds=None, seconds=None)
            task["status"] = "pending"
            task["retries"] += 1
        if task["status"] == "completed" and not completed_valid(task, self.run):
            task["status"] = "pending"
            task.pop("completed_at", None)
            task["retries"] += 1
        if self.cancelled(task) and task["status"] != "completed":
            task["status"] = "cancelled"
        self.tasks[task["id"]] = task
        self.save(task)
        return task

    def lease(self):
        if not self.leased:
            self.client.acquire(self.args.lease_wait)
            self.leased = True

    def release(self):
        if self.leased:
            try:
                result = self.client.release()
                self.sessions.append(result)
                for scope, stats in result.get("by_task", {}).items():
                    tid = self.scope_tasks.get(scope, scope)
                    if tid in self.tasks:
                        task = self.tasks[tid]
                        total = task.setdefault("model_stats", {})
                        for key, value in stats.items():
                            if value is not None:
                                total[key] = (total.get(key) or 0) + value
                        self.save(task)
            finally:
                self.leased = False
                self.bound.clear()
                self.scope_tasks.clear()

    def progress(self, task, phase, model=None):
        task["current_phase"] = phase
        task["current_model"] = model
        done = {r["phase"] for r in task["phase_runs"] if r.get("status") == "done"}
        task["phase_progress"] = {"completed": len(done), "total": len(PHASES)}
        self.save(task)
        print("V4_PROGRESS " + json.dumps({"task_id": task["id"], "phase": phase, "model": model,
              "status": "running", **task["phase_progress"]}, ensure_ascii=False), flush=True)

    def phase(self, tasks, phase):
        activation_errors = {}
        for task in phase_order(tasks, phase):
            if task["status"] not in ("pending", "running"):
                continue
            if self.cancelled(task):
                task["status"] = "cancelled"
                self.save(task)
                continue
            tid = task["id"]
            row = {"phase": phase, "started_at": time.time(), "status": "running"}
            task["phase_runs"].append(row)
            task["status"] = "running"
            self.save(task)
            start = time.monotonic()
            try:
                snapshot = task["model_snapshot"]
                with task_models(self.config, snapshot, phase):
                    role = needed_role(task, phase, self.run, self.config)
                stage_model = model_for_phase(snapshot, phase)
                model = stage_model if role else None
                scope = digest_data({"task": tid, "phase": phase})[:20] if snapshot.get("stages") else tid
                self.scope_tasks[scope] = tid
                self.progress(task, phase, model)
                detail_path = self.meta / "progress" / (tid + ".json")
                def detail(event):
                    write_json(detail_path, dict(event, phase=phase, updated_at=time.time()))

                def observe(line):
                    event = output_progress(phase, line)
                    if event:
                        detail(event)

                detail({"event": "waiting_model" if role else "processing"})
                if role:
                    self.lease()
                if self.leased and scope not in self.bound:
                    self.client.bind(scope, phase_snapshot(snapshot, phase))
                    self.bound.add(scope)
                if role:
                    key = execution_key(model)
                    if key in activation_errors:
                        raise RuntimeError(activation_errors[key])
                    try:
                        activation_start = time.monotonic()
                        activation_timeout = sum(self.info["timeouts"][k] for k in
                                                 ("startup_timeout", "drain_seconds", "stop_timeout", "kill_timeout")) + 20
                        self.client.activate(role, scope, activation_timeout)
                        row["activation_seconds"] = time.monotonic() - activation_start
                        row["model"] = model
                        self.save(task)
                        detail({"event": "processing"})
                    except ManagerClientError as exc:
                        activation_errors[key] = str(exc)
                        raise
                jf = job_file(task, self.meta)
                env = self.client.environment(snapshot["models"], scope, self.timeout,
                                              stage_model if snapshot.get("stages") else None)
                glossary_model = model_for_phase(snapshot, "glossary")
                if glossary_model:
                    env["AUTOSLICE_V4_GLOSSARY_MODEL"] = json.dumps(glossary_model, allow_nan=False)
                env.update(PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1")
                if phase == "titles":
                    env.update(FLASHRT_METRICS_PATH=str(work_dir(task) / "metrics.jsonl"), FLASHRT_STAGE="5")
                print(f"[{tid}] {phase}", flush=True)
                result = execute(command_for(phase, jf, task), env, self.meta / "logs" / (tid + ".log"),
                                 lambda: self.cancelled(task), self.root_lock, self.meta / "active_child.json", observe)
                check_snapshot(task["source"], task["source_snapshot"])
                row.update(result)
                if result["status"] == "cancelled":
                    task["status"] = "cancelled"
                elif result["status"] == "failed":
                    task["status"] = "failed"
                    task["error"] = f"{phase} exited with code {result['exit_code']}"
                    if result.get("error"):
                        task["error"] += ": " + result["error"]
                elif phase == "export":
                    task["status"] = "completed"
                    task.pop("error", None)
                    task["completed_at"] = time.time()
                else:
                    task["status"] = "running"
            except (OSError, ValueError, RuntimeError, KeyError) as exc:
                row.update(status="failed", seconds=time.monotonic()-start, error=str(exc))
                task["status"], task["error"] = "failed", str(exc)
                print(f"[{tid}] {phase} failed: {exc}", flush=True)
            finally:
                row["ended_at"] = time.time()
                row["wall_seconds"] = time.monotonic() - start
                task["current_model"] = None
                if task["status"] in ("completed", "failed", "cancelled"):
                    task["current_phase"] = None
                done = {r["phase"] for r in task["phase_runs"] if r.get("status") == "done"}
                task["phase_progress"] = {"completed": len(done), "total": len(PHASES)}
                self.save(task)
                print("V4_PROGRESS " + json.dumps({"task_id": tid, "phase": phase, "model": None,
                      "status": task["status"], **task["phase_progress"]}, ensure_ascii=False), flush=True)
                out = Path(task["out"])
                if (work_dir(task) / "job_state.json").is_file():
                    write_json(out / "task_metrics_v4.json", self.task_metrics(task))
                if hasattr(self, "batch_id"):
                    self.report(self.batch_id, self.ordered, self.started, final=False)

    @staticmethod
    def task_metrics(task):
        rows = task["phase_runs"]
        first = min((r["started_at"] for r in rows), default=None)
        end = task.get("completed_at") or time.time()
        legacy = {}
        if task.get("out"):
            path = Path(task["out"]) / "task_metrics.json"
            if path.is_file():
                try:
                    m = read(path)
                    events = m.get("event_counts", {})
                    legacy = {"cache_hits": sum(v for k, v in events.items() if k.endswith("cache_hit")),
                              "http_attempts": sum(v.get("http_attempts", 0) for v in m.get("requests", {}).values()),
                              "input_tokens": m.get("llm", {}).get("input_tokens"),
                              "output_tokens": m.get("llm", {}).get("output_tokens"),
                              "asr_seconds": m.get("asr", {}).get("application_seconds"),
                              "llm_seconds": sum(v.get("application_seconds", 0) for v in
                                                 m.get("llm", {}).get("by_operation", {}).values()),
                              "ffmpeg_video_seconds": sum(v.get("elapsed_seconds", 0) for v in
                                                         m.get("video_events", []) if v.get("kind") == "video_encode")}
                except (OSError, ValueError, TypeError):
                    pass
        return {"task_id": task["id"], "status": task["status"], "retries": task["retries"],
                "model_snapshot": task.get("model_snapshot"), "current_phase": task.get("current_phase"),
                "current_model": task.get("current_model"), "phase_progress": task.get("phase_progress"),
                "phase_runs": rows, "active_seconds": sum((r.get("wall_seconds", r.get("seconds")) or 0) for r in rows),
                "wall_since_first_start_seconds": end-first if first is not None else None,
                "model": task.get("model_stats"), "v3_metrics": legacy,
                "peak_rss_bytes": max((r["peak_rss_bytes"] for r in rows if r.get("peak_rss_bytes") is not None), default=None),
                "cpu_seconds": sum(r["cpu_seconds"] for r in rows if r.get("cpu_seconds") is not None)
                    if any(r.get("cpu_seconds") is not None for r in rows) else None,
                "error": task.get("error")}

    def run_group(self, tasks):
        try:
            for phase in PHASES:
                if phase == "export":
                    self.release()
                self.phase(tasks, phase)
                if STOP.is_set():
                    break
        finally:
            self.release()

    def report(self, batch_id, ordered, started, final=True):
        states = [self.tasks[t]["status"] for t in ordered if t in self.tasks]
        status = ("running" if "running" in states and not final else
                  "failed" if "failed" in states else "cancelled" if "cancelled" in states or STOP.is_set()
                  else "completed" if all(s == "completed" for s in states)
                  else "running" if "running" in states else "pending")
        for t in ordered if final else []:
            task = self.tasks.get(t)
            if task and task.get("out") and (work_dir(task) / "job_state.json").is_file():
                write_json(Path(task["out"]) / "task_metrics_v4.json", self.task_metrics(task))
        result = {"batch_id": batch_id, "status": status, "updated_at": time.time(),
                  "wall_seconds": time.monotonic()-started, "tasks": [
                      {"id": t, "status": self.tasks[t]["status"], "output": self.tasks[t]["out"],
                       "metrics": self.task_metrics(self.tasks[t])} for t in ordered if t in self.tasks],
                  "manager_sessions": self.sessions}
        write_json(self.meta / "batches" / (batch_id + ".json"), result)
        return result


def run_command(args):
    started = time.monotonic()
    client = ManagerClient(args.manager_url, token_file=args.token_file)
    info = client.request("/v1/status")
    timeout = configure_models(client, info)
    import config
    import run
    resolved = {}

    def resolve_models(document):
        key = json.dumps(document, sort_keys=True, ensure_ascii=False, allow_nan=False)
        if key not in resolved:
            resolved[key] = resolve_document(client, document)
        return resolved[key]

    if args.model_config:
        default_snapshot = resolve_models(read_document(args.model_config))
    elif args.preset:
        default_snapshot = resolve_models(PresetStore().load(args.preset))
    else:
        default_snapshot = client.validate()
    checks = run.envcheck.check_processing()
    bad = [(name, message) for status, name, message in checks if status == "bad"]
    if bad:
        raise RuntimeError("Application checks failed: " + str(bad))
    if args.command == "single":
        source = Path(args.input).expanduser().resolve()
        explicit = args.output
        if explicit is None and source.suffix.lower() == ".json" and source.is_file():
            explicit = read(source).get("out")
        if explicit is None:
            if source.suffix.lower() == ".json" and source.is_file():
                source_media = Path(read(source)["video"]).expanduser().resolve()
            else:
                source_media = source
            explicit = source_media.parent / ("输出_" + source_media.stem)
        out_root = Path(explicit).expanduser().resolve().parent
        inputs = [(source, explicit)]
    else:
        out_root = Path(args.out_root).expanduser().resolve()
        paths = list(args.inputs)
        if args.manifest:
            manifest = Path(args.manifest).expanduser().resolve()
            entries = read(manifest)
            if not isinstance(entries, list) or any(not isinstance(p, str) or not p for p in entries):
                raise ValueError("Batch manifest must be a JSON array of input paths")
            paths.extend(str(manifest.parent / p) if not Path(p).is_absolute() else p for p in entries)
        if not paths:
            raise ValueError("Provide batch inputs or a manifest")
        inputs = [(Path(p), None) for p in paths]

    def make_spec(source, output):
        spec = normalize(source, output, args, run, config, default_snapshot, resolve_models)
        if spec["out"] is None:
            spec["out"] = str(out_root / (safe_stem(Path(spec["source"])) + "-" + spec["id"]))
        out = Path(spec["out"])
        state = work_dir(spec) / "job_state.json"
        if state.is_file():
            old_identity = read(state)["identity"]
            if digest_data(old_identity) != spec["identity_sha256"]:
                options = {"timestamps_only": spec["timestamps_only"], "descriptions": spec["descriptions"],
                           "subtitles": not spec["no_subtitles"], "source_name": spec["source_name"],
                           "source_id": spec["source_id"]}
                options.update({key: True for key in ("no_descriptions", "no_titles") if spec.get(key)})
                with task_models(config, spec["model_snapshot"]):
                    new_identity = run.identity(Path(spec["source"]), spec["target"], spec["chapter_mode"],
                                                options, spec["video_sha256"], spec["model_snapshot"])
                changed = [key for key, value in new_identity.get("stages", {}).items()
                           if old_identity.get("stages", {}).get(key) != value]
                changed_inference = [key for key, value in new_identity.get("inference", {}).items()
                                     if old_identity.get("inference", {}).get(key) != value]
                raise ValueError("Output belongs to a different task configuration; changed stages=" + str(changed)
                                 + ", inference=" + str(changed_inference))
        elif out.exists() and any(out.iterdir()):
            raise ValueError("Output is not empty and has no verified job state")
        if args.command == "single" and args.reuse_from:
            spec["reuse_from"] = str(Path(args.reuse_from).expanduser().resolve())
            spec["trust_legacy_runtime_config"] = args.trust_legacy_runtime_config
        return spec

    def make_plan(specs):
        def decision(task, phase):
            with task_models(config, task["model_snapshot"], phase):
                return preview_decision(task, phase, run, config)
        return preview_plan(specs, args.command, decision)

    if args.plan:
        specs, errors = [], []
        for source, output in inputs:
            try:
                spec = make_spec(source, output)
                if all(t["id"] != spec["id"] for t in specs):
                    specs.append(spec)
            except (OSError, ValueError, RuntimeError, KeyError) as exc:
                errors.append({"source": str(source), "error": str(exc)})
        plan = make_plan(specs)
        if errors:
            plan["errors"] = errors
        print(json.dumps(plan, ensure_ascii=False, indent=2, allow_nan=False))
        return 1 if errors else 0

    meta = out_root / ".auto-slice-v4"
    with DirectoryLock(meta / "scheduler.lock") as root_lock:
        scheduler = Scheduler(meta, client, info, timeout, run, config, args, root_lock)
        ordered, selected = [], []
        for source, output in inputs:
            try:
                spec = make_spec(source, output)
                if spec["id"] in ordered:
                    continue
                ordered.append(spec["id"])
                task = scheduler.register(spec)
                if task:
                    selected.append(task)
            except (OSError, ValueError, RuntimeError, KeyError) as exc:
                if args.command == "single":
                    raise
                tid = digest_data({"invalid_source": str(source.resolve()), "error": type(exc).__name__})[:20]
                spec = {"id": tid, "source": str(source.resolve()), "out": None, "identity_sha256": None,
                        "status": "failed", "phase_runs": [], "retries": 0, "error": str(exc)}
                scheduler.tasks[tid] = spec
                scheduler.save(spec)
                ordered.append(tid)
        if args.retry and any(t not in ordered for t in args.retry):
            raise ValueError("A requested retry ID is not present in these inputs")
        batch_id = digest_data({"mode": args.command, "tasks": ordered})[:20]
        scheduler.batch_id, scheduler.ordered, scheduler.started = batch_id, ordered, started
        write_json(meta / "plans" / (batch_id + ".json"),
                   make_plan([scheduler.tasks[t] for t in ordered if scheduler.tasks[t].get("model_snapshot")]))
        scheduler.report(batch_id, ordered, started, final=False)
        print("Batch ID:", batch_id, flush=True)
        try:
            if args.command == "single":
                for task in selected:
                    scheduler.run_group([task])
            else:
                scheduler.run_group(selected)
        finally:
            result = scheduler.report(batch_id, ordered, started)
        print("Batch report:", meta / "batches" / (batch_id + ".json"), flush=True)
        return 0 if result["status"] == "completed" else 1


def status_command(args):
    meta = Path(args.out_root).expanduser().resolve() / ".auto-slice-v4"
    folder = meta / ("batches" if args.batch else "tasks")
    if args.batch:
        files = [folder / (valid_id(args.batch) + ".json")]
    else:
        files = sorted(folder.glob("*.json")) if folder.exists() else []
    for path in files:
        print(json.dumps(read(path), ensure_ascii=False, indent=2))
    return 0


def cancel_command(args):
    meta = Path(args.out_root).expanduser().resolve() / ".auto-slice-v4"
    ids = read(meta / "batches" / (valid_id(args.batch) + ".json"))["tasks"] if args.batch else None
    if ids is not None:
        ids = [t["id"] for t in ids]
    else:
        ids = args.task
    for tid in ids:
        valid_id(tid)
        task = read(task_path(meta, tid))
        if task["status"] not in ("completed", "failed", "cancelled"):
            path = cancel_path(meta, tid)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
            try:
                with DirectoryLock(meta / "scheduler.lock"):
                    task = read(task_path(meta, tid))
                    if task["status"] in ("pending", "running"):
                        task["status"] = "cancelled"
                        write_json(task_path(meta, tid), task)
            except RuntimeError:
                pass
            print("Cancellation requested:", tid)
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("single", "batch"):
        p = sub.add_parser(name)
        if name == "single":
            p.add_argument("input", help="Media path or V3 job JSON")
            p.add_argument("output", nargs="?")
            p.add_argument("--reuse-from", help="Import verified V3/V2 caches into a new output")
            p.add_argument("--trust-legacy-runtime-config", action="store_true",
                           help="Confirm legacy model launch settings match the current host configuration")
        else:
            p.add_argument("inputs", nargs="*")
            p.add_argument("--manifest", help="JSON array of media or job paths, relative to the manifest")
            p.add_argument("--out-root", required=True)
        p.add_argument("--manager-url", default=os.environ.get("AUTOSLICE_MANAGER_URL", "http://127.0.0.1:8799"))
        p.add_argument("--token-file")
        models = p.add_mutually_exclusive_group()
        models.add_argument("--model-config", help="Task model selection or pinned snapshot JSON")
        models.add_argument("--preset", help="Use a saved model preset")
        p.add_argument("--plan", action="store_true", help="Preview the execution plan without starting models")
        p.add_argument("--lease-wait", type=float, default=300)
        p.add_argument("--chapter-mode", choices=("balanced", "strict", "semantic"))
        p.add_argument("--target-min", type=float)
        p.add_argument("--target-max", type=float)
        p.add_argument("--semantic-only", action="store_true")
        p.add_argument("--timestamps-only", action="store_true")
        p.add_argument("--descriptions", action="store_true")
        p.add_argument("--no-subtitles", action="store_true")
        p.add_argument("--retry-failed", action="store_true")
        p.add_argument("--retry-cancelled", action="store_true")
        p.add_argument("--retry", action="append", default=[], type=valid_id)
    p = sub.add_parser("status")
    p.add_argument("--out-root", required=True)
    p.add_argument("--batch")
    p = sub.add_parser("cancel")
    p.add_argument("--out-root", required=True)
    group = p.add_mutually_exclusive_group(required=True)
    group.add_argument("--batch")
    group.add_argument("--task", action="append", type=valid_id)
    args = parser.parse_args(argv)
    if args.command == "single" and args.trust_legacy_runtime_config and not args.reuse_from:
        parser.error("--trust-legacy-runtime-config requires --reuse-from")
    if args.command == "status":
        return status_command(args)
    if args.command == "cancel":
        return cancel_command(args)

    def request_stop(signum, frame):
        STOP.set()

    signal.signal(signal.SIGINT, request_stop)
    signal.signal(signal.SIGTERM, request_stop)
    return run_command(args)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError, RuntimeError, KeyError) as exc:
        print("V4 scheduler:", exc, file=sys.stderr)
        raise SystemExit(1)
