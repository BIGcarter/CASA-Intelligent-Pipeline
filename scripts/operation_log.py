"""Append agent and CASA operations to a shared workflow JSONL file."""

from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
import fcntl
import json
from pathlib import Path


_stage = ContextVar("operation_stage", default=None)


def now():
    return datetime.now(timezone.utc).isoformat()


def append_operation(path, event):
    if not isinstance(event, dict):
        raise ValueError("An operation must be a JSON object")
    for field in ("action", "reason"):
        if not isinstance(event.get(field), str) or not event[field].strip():
            raise ValueError(f"An operation needs a nonempty {field}")
    if event.get("outcome") not in ("succeeded", "failed", "interrupted"):
        raise ValueError("Operation outcome must be succeeded, failed, or interrupted")

    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+", encoding="utf-8") as stream:
        fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
        stream.seek(0)
        last_line = None
        for line in stream:
            last_line = line
        if last_line is not None and not last_line.endswith("\n"):
            raise ValueError(f"Missing final newline in operation log: {path}")
        step = 1 if last_line is None else json.loads(last_line)["step"] + 1
        record = {**event, "step": step, "timestamp": now()}
        stream.write(json.dumps(record, ensure_ascii=False, allow_nan=False) + "\n")


@contextmanager
def record_operation(path, event):
    if path is None:
        yield
        return

    record = {**event, "started_at": now()}
    try:
        yield record
    except BaseException as exc:
        record["outcome"] = "failed" if isinstance(exc, Exception) else "interrupted"
        record["error"] = str(exc) or type(exc).__name__
        append_operation(path, record)
        raise
    else:
        record.setdefault("outcome", "succeeded")
        append_operation(path, record)


@contextmanager
def record_stage(path, event):
    token = _stage.set((path, event))
    try:
        with record_operation(path, event):
            yield
    finally:
        _stage.reset(token)


@contextmanager
def record_casa_task(name, params):
    stage = _stage.get()
    if stage is None or stage[0] is None:
        yield
        return

    path, stage_event = stage
    event = {
        key: stage_event[key]
        for key in ("reason", "run_dir", "stage_id", "attempt")
    }
    event.update(action=f"run {name}", kind="casa_task", params=params)
    with record_operation(path, event) as record:
        yield record


def call_casa_task(name, task, /, **params):
    with record_casa_task(name, params) as record:
        result = task(**params)
        if record is not None and result is False:
            record.update(outcome="failed", error="CASA task returned False")
        return result


def parameter_changes(before, after, path=""):
    """Return changes by JSON Pointer, preserving the difference between null and absent."""
    if isinstance(before, dict) and isinstance(after, dict):
        changes = []
        for key in sorted(before.keys() | after.keys()):
            child = path + "/" + key.replace("~", "~0").replace("/", "~1")
            if key not in before:
                changes.append({"path": child, "after": after[key]})
            elif key not in after:
                changes.append({"path": child, "before": before[key]})
            else:
                changes.extend(parameter_changes(before[key], after[key], child))
        return changes
    if json.dumps(before, sort_keys=True) == json.dumps(after, sort_keys=True):
        return []
    return [{"path": path, "before": before, "after": after}]
