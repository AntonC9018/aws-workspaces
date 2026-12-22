#!/usr/bin/env python3
"""Run a command in a bounded, detached job and persist its outcome."""
import json
import math
import os
import signal
from pathlib import Path
import subprocess
import sys
import time

WINDOWS = os.name == "nt"
if WINDOWS:
    import workspace_windows as windows

LEASE_HEADROOM_SECONDS = 300


def write_text_atomic(path: Path, content: str) -> None:
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(content)
    if WINDOWS:
        windows.retry_sharing(lambda: os.replace(temp, path))
    else:
        os.replace(temp, path)


def write_json(path: Path, data: dict) -> None:
    write_text_atomic(path, json.dumps(data))


def read_deadline(path: Path) -> float:
    return float(windows.retry_sharing(path.read_text) if WINDOWS else path.read_text())


def lease(*args: str) -> None:
    command = ([sys.executable, str(Path(__file__).with_name("workspace_lease.py"))] if WINDOWS else
               ["sudo", "/usr/local/bin/workspace-lease"])
    subprocess.run([*command, *args], check=True)


class ProcessGroup:
    """A command and its process group. systemd kills anything that outlives the unit."""

    def __init__(self, command, log):
        self._process = subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)

    @property
    def returncode(self):
        return self._process.returncode

    def poll(self):
        return self._process.poll()

    def terminate(self):
        os.killpg(self._process.pid, signal.SIGTERM)
        try:
            self._process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            os.killpg(self._process.pid, signal.SIGKILL)
            self._process.wait()

    def close(self):
        pass


def finalize(job: str, result: Path, details: dict) -> None:
    record_path = result / "result.json"
    record = json.loads(record_path.read_text()) if record_path.exists() else {"job": job}
    record.update(details)
    record.setdefault("finished", time.time())
    write_json(record_path, record)
    lease("release", "--owner", f"job:{job}")


def run(job: str, result: Path, seconds: int, command: list[str]) -> int:
    now = time.time()
    deadline_file = result / "deadline"
    deadline = None
    if deadline_file.exists():
        try:
            parsed = read_deadline(deadline_file)
            if math.isfinite(parsed):
                deadline = parsed
        except ValueError:
            deadline = None
    if deadline is None:
        deadline = now + seconds
        write_text_atomic(deadline_file, str(deadline))
    remaining = math.ceil(deadline - now)
    record = {"job": job, "command": command, "cwd": os.getcwd(), "started": now}
    if remaining <= 0:
        record.update(timed_out=True, exit_status=124, finished=now)
        write_json(result / "result.json", record)
        return 124
    # Restore/ensure the bounded guest job lease so an external unit restart cannot drop it after ExecStopPost.
    lease("hold", str(remaining + LEASE_HEADROOM_SECONDS), "--owner", f"job:{job}")
    write_json(result / "result.json", record)
    status = 1
    try:
        with (result / "output.log").open("wb") as log:
            process = (windows.ProcessTree if WINDOWS else ProcessGroup)(command, log)
            try:
                while process.poll() is None:
                    if time.time() >= read_deadline(deadline_file):
                        record["timed_out"] = True
                        process.terminate()
                        break
                    time.sleep(0.25)
            finally:
                process.close()
            status = 124 if record.get("timed_out") else process.returncode
        record.update(exit_status=status, finished=time.time())
    except OSError as error:
        record.update(error=str(error), exit_status=1, finished=time.time())
    write_json(result / "result.json", record)
    return status


def supervise(job: str, result: Path) -> None:
    """Windows only: do the work of the systemd unit and its ExecStopPost."""
    with windows.exclusive_lock(result / "running.lock"):
        spec = json.loads((result / "spec.json").read_text())
        outcome = {"service_result": "success"}
        try:
            os.chdir(spec["directory"])
            run(job, result, spec["timeout"], spec["command"])
        except Exception as error:
            outcome = {"service_result": "supervisor-failed", "error": str(error), "exit_status": 1}
        finalize(job, result, outcome)


def is_finishing(job: str) -> bool:
    record = Path.home() / ".local/state/coder-jobs" / job / "result.json"
    return record.exists() and "finished" in json.loads(windows.retry_sharing(record.read_text))


def main() -> int:
    action, *args = sys.argv[1:]
    if action == "active":
        # Windows only; the controller asks systemd on Linux.
        jobs = windows.active_jobs()
        print(json.dumps([job for job in jobs if not is_finishing(job)] if args == ["--unfinished"] else jobs))
        return 0
    job, *args = args
    result = Path.home() / ".local/state/coder-jobs" / job
    result.mkdir(parents=True, exist_ok=True)
    if action == "extend":
        write_text_atomic(result / "deadline", str(time.time() + int(args[0])))
    elif action == "finalize":
        finalize(job, result, {"service_result": os.environ.get("SERVICE_RESULT"),
                               "service_exit_code": os.environ.get("EXIT_CODE"),
                               "service_exit_status": os.environ.get("EXIT_STATUS")})
    elif action == "run":
        seconds, *command = args
        return run(job, result, int(seconds), command)
    elif action == "start":
        write_json(result / "spec.json", json.load(sys.stdin))
        windows.start_job_supervisor(job, [sys.executable, __file__, "supervise", job])
    elif action == "supervise":
        supervise(job, result)
    else:
        raise ValueError(f"Unknown action: {action}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
