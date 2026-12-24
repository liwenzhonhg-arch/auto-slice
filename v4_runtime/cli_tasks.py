"""Structured CLI tasks and background access to the existing V4 scheduler."""
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .plans import PHASES
from .processes import fingerprint, process_info, same_process
from .scheduler import read, safe_stem
from state import digest_data, write_json

ROOT = Path(__file__).resolve().parents[1]
RUN_ID = re.compile(r"[0-9a-f]{12}\Z")
PHASE_NAMES = {
    "prepare": "视频及音频预处理", "asr": "语音识别", "glossary": "术语提取",
    "correction": "文本纠错",
    "plan": "Embedding 语义分章", "describe": "内容导读", "titles": "标题生成",
    "export": "导出结果",
}


def state_root():
    default = Path(os.environ.get("XDG_STATE_HOME", "~/.local/state")).expanduser() / "auto-slice-v4/cli"
    return Path(os.environ.get("AUTOSLICE_CLI_STATE", str(default))).expanduser().resolve()


@dataclass
class TaskSpec:
    mode: str
    sources: list
    output_root: str
    snapshot: dict
    options: dict
    processing: dict
    reuse_sources: dict = field(default_factory=dict)

    def document(self):
        return dict(format=1, **asdict(self))

    @classmethod
    def from_document(cls, value):
        if not isinstance(value, dict) or value.get("format") != 1:
            raise ValueError("任务配置版本无效")
        return cls(**{key: value[key] for key in cls.__dataclass_fields__ if key in value})

    def outputs(self):
        if self.mode not in ("single", "batch") or not self.sources:
            raise ValueError("任务类型或素材为空")
        if self.mode == "single" and len(self.sources) != 1:
            raise ValueError("单视频任务只能选择一个素材")
        if len(set(self.sources)) != len(self.sources):
            raise ValueError("素材不能重复")
        result = []
        for source in self.sources:
            path = Path(source)
            if not path.is_absolute() or not path.is_file():
                raise ValueError("素材不存在：" + source)
            st = path.stat()
            identity = digest_data({"source": source, "size": st.st_size, "mtime_ns": st.st_mtime_ns,
                                    "snapshot": self.snapshot, "options": self.options,
                                    "processing": self.processing})[:12]
            result.append(str(Path(self.output_root) / (safe_stem(path) + "-" + identity)))
        return result


def write_task_files(directory, spec, outputs):
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    write_json(directory / "models.json", spec.snapshot)
    jobs = []
    for index, (source, output) in enumerate(zip(spec.sources, outputs, strict=True)):
        job = dict(spec.options, video=source, out=output)
        if source in spec.reuse_sources:
            job["reuse_partial_asr_from"] = spec.reuse_sources[source]
        path = directory / "jobs" / (str(index) + ".json")
        write_json(path, job)
        jobs.append(str(path))
    write_json(directory / "manifest.json", jobs)


def scheduler_args(directory, spec, manager, plan=False, retry=False):
    directory = Path(directory)
    if spec.mode == "single":
        args = ["single", str(directory / "jobs/0.json")]
    else:
        args = ["batch", "--manifest", str(directory / "manifest.json"), "--out-root", spec.output_root]
    args += ["--manager-url", manager["url"], "--token-file", manager["token_file"],
             "--model-config", str(directory / "models.json")]
    if plan:
        args.append("--plan")
    if retry:
        args += ["--retry-failed", "--retry-cancelled"]
    return args


def task_environment(spec):
    env = dict(os.environ)
    env.pop("AUTOSLICE_MANAGER_TOKEN", None)
    for key, value in spec.processing.items():
        env["FLASHRT_" + key.upper()] = value if isinstance(value, str) else json.dumps(value, allow_nan=False)
    env.update(PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1", PYTHONDONTWRITEBYTECODE="1")
    return env


def preview(spec, manager, outputs=None):
    outputs = outputs or spec.outputs()
    drafts = state_root() / "drafts"
    drafts.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.TemporaryDirectory(prefix="plan-", dir=drafts) as temp:
        write_task_files(temp, spec, outputs)
        command = [sys.executable, str(ROOT / "code/run_v4.py"),
                   *scheduler_args(temp, spec, manager, plan=True)]
        result = subprocess.run(command, cwd=ROOT, env=task_environment(spec),
                                capture_output=True, text=True, encoding="utf-8", errors="replace")
        if result.returncode:
            raise RuntimeError((result.stderr or result.stdout)[-2000:].strip())
        try:
            plan = json.loads(result.stdout)
        except ValueError as exc:
            raise RuntimeError("调度器返回的计划格式无效") from exc
        if plan.get("errors") or len(plan["tasks"]) != len(spec.sources):
            raise RuntimeError("计划包含无效素材：" + str(plan.get("errors", [])))
        return plan


def run_directory(run_id):
    if not isinstance(run_id, str) or not RUN_ID.fullmatch(run_id):
        raise ValueError("任务记录编号无效")
    return state_root() / "runs" / run_id


def worker_identity(directory):
    for name in ("worker.json", "spawned.json"):
        try:
            return read(directory / name)
        except FileNotFoundError:
            pass
    raise FileNotFoundError("后台进程记录不存在")


def worker_alive(directory):
    try:
        ident = worker_identity(directory)
        info = process_info(ident["pid"])
        return bool(info and info["state"] != "Z" and same_process(ident))
    except (OSError, ValueError, KeyError, TypeError):
        return False


def load_run(run_id):
    directory = run_directory(run_id)
    record = read(directory / "run.json")
    if record["status"] in ("queued", "running") and not worker_alive(directory):
        if ((directory / "worker.json").exists() or (directory / "spawned.json").exists()
                or time.time() - record["created_at"] > 10):
            record["status"] = "interrupted"
    return record


def list_runs():
    root = state_root() / "runs"
    records = []
    if root.is_dir():
        for path in root.iterdir():
            if RUN_ID.fullmatch(path.name) and (path / "run.json").is_file():
                records.append(load_run(path.name))
    return sorted(records, key=lambda row: row["created_at"], reverse=True)


def launch(spec, manager, plan, outputs, retry=False):
    if sys.platform != "linux":
        raise RuntimeError("后台任务需要 Linux")
    run_id = uuid.uuid4().hex[:12]
    directory = run_directory(run_id)
    directory.mkdir(parents=True, mode=0o700)
    write_task_files(directory, spec, outputs)
    record = {"id": run_id, "created_at": time.time(), "status": "queued",
              "spec": spec.document(), "manager": manager, "outputs": outputs,
              "plan": plan, "retry": retry}
    write_json(directory / "run.json", record)
    command = [sys.executable, "-B", "-m", "v4_runtime.cli_tasks", "_worker", run_id]
    try:
        with (directory / "worker.log").open("a", encoding="utf-8") as log:
            proc = subprocess.Popen(command, cwd=ROOT, env=task_environment(spec),
                                    stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                                    start_new_session=True, close_fds=True)
        try:
            write_json(directory / "spawned.json", fingerprint(proc.pid))
        except RuntimeError:
            pass
        threading.Thread(target=proc.wait, daemon=True).start()
    except OSError as exc:
        record.update(status="failed", error=str(exc), ended_at=time.time())
        write_json(directory / "run.json", record)
        raise
    return run_id


def cancel(run_id):
    directory = run_directory(run_id)
    record = load_run(run_id)
    if record["status"] not in ("queued", "running"):
        raise ValueError("任务已结束，无法取消")
    ident = worker_identity(directory)
    if (not same_process(ident) or ident["uid"] != os.getuid()
            or ident["group"] != ident["pid"] or ident["session"] != ident["pid"]):
        raise RuntimeError("无法核实本应用的后台进程")
    (directory / "cancel").touch()
    if (directory / "worker.json").exists():
        try:
            os.kill(ident["pid"], signal.SIGTERM)
        except ProcessLookupError:
            pass


def task_states(record):
    meta = Path(record["spec"]["output_root"]) / ".auto-slice-v4"
    rows = []
    for item, output in zip(record["plan"]["tasks"], record["outputs"], strict=True):
        path = meta / "tasks" / (item["id"] + ".json")
        try:
            row = read(path)
            if row.get("out") != output:
                row = {}
        except (OSError, ValueError):
            row = {}
        rows.append(dict(row, id=item["id"], source=item["source"], out=output))
    return rows


def task_detail(record, task_id):
    path = Path(record["spec"]["output_root"]) / ".auto-slice-v4/progress" / (task_id + ".json")
    try:
        return read(path)
    except (OSError, ValueError):
        return {}


def worker(run_id):
    import fcntl
    from . import scheduler

    directory = run_directory(run_id)
    record = read(directory / "run.json")
    spec = TaskSpec.from_document(record["spec"])
    queue_lock = state_root() / "queue.lock"
    queue_lock.parent.mkdir(parents=True, exist_ok=True, mode=0o700)

    def stop(*_):
        scheduler.STOP.set()

    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)
    write_json(directory / "worker.json", fingerprint(os.getpid()))
    try:
        with queue_lock.open("a+b") as lock:
            while True:
                if scheduler.STOP.is_set() or (directory / "cancel").exists():
                    record["status"] = "cancelled"
                    return 1
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    time.sleep(.3)
                    continue
                earlier = any(r["status"] == "queued" and r["created_at"] < record["created_at"]
                              for r in list_runs() if r["id"] != run_id)
                if not earlier:
                    break
                fcntl.flock(lock, fcntl.LOCK_UN)
                time.sleep(.3)
            record.update(status="running", started_at=time.time())
            write_json(directory / "run.json", record)
            code = scheduler.main(scheduler_args(directory, spec, record["manager"], retry=record["retry"]))
            record["status"] = "cancelled" if scheduler.STOP.is_set() else "completed" if code == 0 else "failed"
            if code and record["status"] == "failed":
                states = [t.get("status") for t in task_states(record)]
                if "cancelled" in states and "failed" not in states:
                    record["status"] = "cancelled"
            return code
    except (OSError, ValueError, RuntimeError, KeyError) as exc:
        record.update(status="failed", error=str(exc))
        print("CLI worker:", exc, file=sys.stderr, flush=True)
        return 1
    finally:
        record["ended_at"] = time.time()
        write_json(directory / "run.json", record)


if __name__ == "__main__":
    if len(sys.argv) != 3 or sys.argv[1] != "_worker":
        raise SystemExit(2)
    raise SystemExit(worker(sys.argv[2]))
