import json
import os
import signal
import sys
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from subprocess import DEVNULL, PIPE, Popen, TimeoutExpired
from time import monotonic, sleep
from uuid import UUID

import psutil
from sqlalchemy.orm import Session, sessionmaker

from barberopt.integrations.dikidi_control.queue import enqueue_due, has_pending

JOB_SECONDS = 210
BATCH_SECONDS = 300
STOP_SECONDS = 5
POLL_SECONDS = 15


class WorkerStopping(Exception):
    """Stop the dispatcher and release the browser process."""


def _stop_on_signal(_signum: int, _frame: object) -> None:
    raise WorkerStopping()


def _terminate_child(child: Popen[str]) -> None:
    descendants = []
    with suppress(psutil.NoSuchProcess):
        # Playwright launches Chromium in its own process group.
        descendants = psutil.Process(child.pid).children(recursive=True)
    with suppress(ProcessLookupError, PermissionError):
        os.killpg(child.pid, signal.SIGTERM)
    for process in descendants:
        with suppress(psutil.NoSuchProcess):
            process.terminate()
    _, remaining = psutil.wait_procs(descendants, timeout=STOP_SECONDS)
    for process in remaining:
        with suppress(psutil.NoSuchProcess):
            process.kill()
    if child.poll() is None:
        with suppress(ProcessLookupError, PermissionError):
            os.killpg(child.pid, signal.SIGKILL)
        child.kill()
    child.wait(timeout=STOP_SECONDS)


def _child_job(
    profile_dir: Path, connection_id: UUID | None, *, server: bool
) -> dict[str, object]:
    command = [
        sys.executable,
        "-m",
        "barberopt.integrations.dikidi_control",
        "run-once",
        "--profile-dir",
        str(profile_dir),
    ]
    if connection_id is not None:
        command.extend(("--connection-id", str(connection_id)))
    if server:
        command.append("--allow-server")
    with Popen(
        command,
        stdin=DEVNULL,
        stdout=PIPE,
        stderr=DEVNULL,
        text=True,
        start_new_session=True,
    ) as child:
        try:
            output, _ = child.communicate(timeout=JOB_SECONDS)
        except TimeoutExpired:
            return {"status": "worker_timeout"}
        finally:
            if child.poll() is None:
                _terminate_child(child)
    try:
        result = json.loads(output)
    except ValueError:
        return {"status": "worker_error"}
    if not isinstance(result, dict) or not isinstance(result.get("status"), str):
        return {"status": "worker_error"}
    return result


def dispatch(
    factory: sessionmaker[Session],
    *,
    profile_dir: Path,
    connection_id: UUID | None,
    server: bool,
    once: bool,
    scheduled: bool,
    poll_seconds: int,
    max_jobs: int,
) -> int:
    previous = signal.signal(signal.SIGTERM, _stop_on_signal)
    try:
        while True:
            deadline = monotonic() + BATCH_SECONDS
            with factory.begin() as session:
                if scheduled:
                    enqueue_due(session, at=datetime.now(UTC))
            for _ in range(max_jobs):
                if monotonic() + JOB_SECONDS + 2 * STOP_SECONDS >= deadline:
                    break
                with factory() as session:
                    ready = has_pending(
                        session, at=datetime.now(UTC), connection_id=connection_id
                    )
                if not ready:
                    break
                result = _child_job(profile_dir, connection_id, server=server)
                status = result["status"]
                if status == "no_job":
                    break
                print(json.dumps(result, default=str, ensure_ascii=False), flush=True)
                if status in {"worker_error", "database_unavailable"}:
                    return 1
            if once:
                return 0
            sleep(poll_seconds)
    except (WorkerStopping, KeyboardInterrupt):
        return 0
    finally:
        signal.signal(signal.SIGTERM, previous)
