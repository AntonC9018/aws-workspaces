#!/usr/bin/env python3
"""Run a command in a bounded systemd job and persist its outcome."""
import json
import math
import os
import signal
from pathlib import Path
import subprocess
import sys
import time

LEASE_HEADROOM_SECONDS = 300


def write_text_atomic(path: Path, content: str) -> None:
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(content)
    os.replace(temp, path)


def write_json(path: Path, data: dict) -> None:
    write_text_atomic(path, json.dumps(data))


action, job, *command = sys.argv[1:]
result = Path.home() / ".local/state/coder-jobs" / job
result.mkdir(parents=True, exist_ok=True)
deadline_file = result / "deadline"
if action == "extend":
    write_text_atomic(deadline_file, str(time.time() + int(command[0])))
    sys.exit(0)
if action == "finalize":
    record_path = result / "result.json"
    record = json.loads(record_path.read_text()) if record_path.exists() else {"job": job}
    record.update(service_result=os.environ.get("SERVICE_RESULT"),
                  service_exit_code=os.environ.get("EXIT_CODE"),
                  service_exit_status=os.environ.get("EXIT_STATUS"))
    record.setdefault("finished", time.time())
    write_json(record_path, record)
    subprocess.run(["sudo", "/usr/local/bin/workspace-lease", "release", "--owner", f"job:{job}"], check=True)
    sys.exit(0)
seconds, *command = command
now = time.time()
deadline = None
if deadline_file.exists():
    try:
        parsed = float(deadline_file.read_text())
        if math.isfinite(parsed):
            deadline = parsed
    except ValueError:
        deadline = None
if deadline is None:
    deadline = now + int(seconds)
    write_text_atomic(deadline_file, str(deadline))
remaining = math.ceil(deadline - now)
record = {"job": job, "command": command, "cwd": os.getcwd(), "started": now}
if remaining <= 0:
    record.update(timed_out=True, exit_status=124, finished=now)
    write_json(result / "result.json", record)
    sys.exit(124)
# Restore/ensure the bounded guest job lease so an external unit restart cannot drop it after ExecStopPost.
subprocess.run(
    ["sudo", "/usr/local/bin/workspace-lease", "hold", str(remaining + LEASE_HEADROOM_SECONDS),
     "--owner", f"job:{job}"],
    check=True,
)
write_json(result / "result.json", record)
status = 1
try:
    with (result / "output.log").open("wb") as log:
        process = subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
        while process.poll() is None:
            if time.time() >= float(deadline_file.read_text()):
                record["timed_out"] = True
                os.killpg(process.pid, signal.SIGTERM)
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    os.killpg(process.pid, signal.SIGKILL)
                    process.wait()
                break
            time.sleep(0.25)
        status = 124 if record.get("timed_out") else process.returncode
    record.update(exit_status=status, finished=time.time())
    write_json(result / "result.json", record)
except OSError as error:
    record.update(error=str(error), exit_status=1, finished=time.time())
    write_json(result / "result.json", record)
sys.exit(status)
