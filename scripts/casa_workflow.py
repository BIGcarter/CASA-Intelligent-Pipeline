"""Run individual CASA stages or a resumable plan in a dedicated directory."""

import argparse
from contextlib import contextmanager
import ctypes
import errno
import fcntl
import hashlib
from importlib import import_module, metadata
import json
import os
from pathlib import Path
import subprocess
import sys
import traceback
import uuid

from operation_log import append_operation, now, parameter_changes, record_stage

TASKS = {
    "workflow_inputs": ("inspect-ms", "listobs", "listobs-summary", "compare-spw", "prepare-ms"),
    "workflow_channels": ("plot-spectra", "validate-linefree", "flag-line"),
    "workflow_science": (
        "selfcal-round", "image-continuum", "subtract-continuum", "image-cube",
        "export-products", "qa",
    ),
}
MODULES = {task: module for module, tasks in TASKS.items() for task in tasks}


def read_json(path):
    with path.open(encoding="utf-8") as stream:
        return json.load(stream)


def write_json(path, value):
    temp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    with temp.open("w", encoding="utf-8") as stream:
        json.dump(value, stream, indent=2, allow_nan=False)
        stream.write("\n")
    temp.replace(path)


@contextmanager
def run_lock(root):
    root.mkdir(parents=True, exist_ok=True)
    with (root / ".lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ValueError(f"Run already active: {root}") from exc
        yield


def runtime():
    versions = {"python": sys.executable, "python_version": sys.version}
    for package in ("casatools", "casatasks", "casaplotms"):
        try:
            versions[package] = metadata.version(package)
        except metadata.PackageNotFoundError:
            versions[package] = None
    sources = Path(__file__).parent
    versions["workflow"] = {
        source.name: hashlib.sha256(source.read_bytes()).hexdigest()
        for source in sorted(sources.iterdir())
        if source.suffix in {".py", ".awk"}
    }

    def git(*args):
        return subprocess.check_output(
            ["git", *args], cwd=sources.parent, stderr=subprocess.DEVNULL, text=True,
        ).strip()

    try:
        versions["git"] = {
            "commit": git("rev-parse", "HEAD"),
            "dirty": bool(git("status", "--porcelain", "--", ".")),
        }
    except (OSError, subprocess.CalledProcessError):
        versions["git"] = None
    return versions


@contextmanager
def task_output(path):
    # CASA also writes from C++, so redirect the descriptors used by the task.
    sys.stdout.flush()
    sys.stderr.flush()
    saved = [os.dup(fd) for fd in (1, 2)]
    try:
        with path.open("w", encoding="utf-8") as stream:
            for fd in (1, 2):
                os.dup2(stream.fileno(), fd)
            try:
                yield
            finally:
                sys.stdout.flush()
                sys.stderr.flush()
                ctypes.CDLL(None).fflush(None)
    finally:
        for fd, original in enumerate(saved, start=1):
            os.dup2(original, fd)
            os.close(original)


def run_task(task, params, output):
    log = output.with_suffix(".log")
    with task_output(log):
        if task in {
            "listobs", "prepare-ms", "flag-line", "selfcal-round",
            "image-continuum", "subtract-continuum", "image-cube", "export-products",
        } and not (task == "flag-line" and params.get("dry_run", True) is True):
            input_directory = Path.cwd()
            try:
                os.chdir(output.parent)
                from casatasks import casalog
                casalog.setlogfile(str(output.with_suffix(".casa.log")))
            finally:
                os.chdir(input_directory)
        module = import_module(MODULES[task])
        return getattr(module, task.replace("-", "_"))(params, output)


def tree_signature(path):
    """Fingerprint paths, sizes and modification times without reading bulk data."""
    digest = hashlib.sha256()
    entries = [path]
    if path.is_dir():
        def raise_walk_error(error):
            raise error

        for root, dirs, files in os.walk(path, onerror=raise_walk_error):
            dirs.sort()
            entries.extend(Path(root) / name for name in dirs + sorted(files))
    for entry in entries:
        if entry.name == "table.lock":
            continue
        stat = entry.stat()
        identity = (str(entry.relative_to(path)), stat.st_size, stat.st_mtime_ns)
        # A CASA reader can create table.lock and change directory mtime.
        if entry.is_dir():
            identity = (identity[0], "directory")
        digest.update(repr(identity).encode())
    return digest.hexdigest()


def input_signatures(value):
    files = {}
    if isinstance(value, dict):
        for child in value.values():
            files.update(input_signatures(child))
    elif isinstance(value, list):
        for child in value:
            files.update(input_signatures(child))
    elif isinstance(value, str) and value:
        try:
            path = Path(value).expanduser().resolve()
            path.stat()
        except OSError as exc:
            # Parameters also include free text and long CASA channel expressions.
            if exc.errno in (errno.ENOENT, errno.ENOTDIR, errno.ENAMETOOLONG):
                return files
            raise
        if path != Path.cwd():
            files[str(path)] = tree_signature(path)
    return files


def resolve(value, results):
    if isinstance(value, dict):
        if value.keys() == {"from", "key"}:
            result = results[value["from"]]
            for part in value["key"].split("."):
                result = result[int(part)] if isinstance(result, list) else result[part]
            return result
        return {key: resolve(child, results) for key, child in value.items()}
    if isinstance(value, list):
        return [resolve(child, results) for child in value]
    return value


def check_references(value, earlier_stages):
    if isinstance(value, dict):
        if value.keys() == {"from", "key"}:
            stage, key = value["from"], value["key"]
            if not isinstance(stage, str) or stage not in earlier_stages:
                raise ValueError(f"Reference must name an earlier stage: {value}")
            if not isinstance(key, str) or not all(key.split(".")):
                raise ValueError(f"Invalid result key: {value}")
        else:
            for child in value.values():
                check_references(child, earlier_stages)
    elif isinstance(value, list):
        for child in value:
            check_references(child, earlier_stages)


def check_plan(plan):
    if not isinstance(plan, dict) or not isinstance(plan.get("stages"), list) or not plan["stages"]:
        raise ValueError("A plan needs a nonempty stages list")
    seen = set()
    for stage in plan["stages"]:
        if not isinstance(stage, dict):
            raise ValueError("Each stage must be an object")
        name = stage.get("id")
        if not isinstance(name, str) or not name or not all(c.isalnum() or c in "_-" for c in name):
            raise ValueError(f"Invalid stage ID: {name!r}")
        if name in seen or stage.get("task") not in MODULES:
            raise ValueError(f"Duplicate stage ID or unknown task: {stage}")
        params = stage.get("params", {})
        if not isinstance(params, dict):
            raise ValueError(f"Stage {name} params must be an object")
        for key in ("reason", "previous_run_dir"):
            if key in stage and (not isinstance(stage[key], str) or not stage[key].strip()):
                raise ValueError(f"Stage {name} {key} must be a nonempty string")
        check_references(params, seen)
        seen.add(name)


def previous_run_attempt(stage, root):
    if "previous_run_dir" not in stage:
        return None
    previous_root = Path(stage["previous_run_dir"]).expanduser().resolve()
    if previous_root == root:
        raise ValueError("previous_run_dir must point to a different run directory")
    attempts = read_json(previous_root / "run.json")["stages"].get(stage["id"], [])
    if not attempts:
        raise ValueError(f"No attempt for stage {stage['id']} in {previous_root / 'run.json'}")
    return attempts[-1]


def perform(root, state, operation_log=None, reason=None):
    results = {}
    state_path = root / "run.json"
    current_runtime = runtime()
    os.chdir(state["input_directory"])
    for stage in state["plan"]["stages"]:
        name, task = stage["id"], stage["task"]
        records = state["stages"].setdefault(name, [])
        attempt = None
        try:
            params = resolve(stage.get("params", {}), results)
            signatures = input_signatures(params)
            previous = records[-1] if records else previous_run_attempt(stage, root)
            if records:
                if previous["status"] == "running":
                    previous.update(status="interrupted", finished_at=now())
                output = Path(previous["output_directory"])
                if (
                    previous["status"] == "complete"
                    and previous["task"] == task
                    and previous["params"] == params
                    and previous["inputs"] == signatures
                    and previous["runtime"] == current_runtime
                    and output.is_dir()
                    and previous["output_signature"] == tree_signature(output)
                ):
                    results[name] = previous["result"]
                    continue
            output = root / "stages" / name / uuid.uuid4().hex[:12]
            output.mkdir(parents=True)
            attempt = {
                "status": "running", "started_at": now(), "task": task,
                "params": params, "inputs": signatures, "runtime": current_runtime,
                "output_directory": str(output),
                "log": str(output.with_suffix(".log")),
                "casa_log": str(output.with_suffix(".casa.log")),
            }
            action = "rerun" if previous is not None else "run"
            event = {
                "action": f"{action} stage {task}", "kind": "stage",
                "reason": reason or stage.get("reason"), "run_dir": str(root),
                "stage_id": name, "attempt": str(output), "params": params,
            }
            if previous is not None:
                event["previous_attempt"] = previous["output_directory"]
                event["previous_task"] = previous["task"]
                event["parameter_changes"] = (
                    parameter_changes(previous["params"], params) if "params" in previous else None
                )
            if operation_log is not None:
                attempt.update({key: event[key] for key in (
                    "reason", "previous_attempt", "previous_task", "parameter_changes",
                ) if key in event})
            records.append(attempt)
            write_json(state_path, state)
            with record_stage(operation_log, event):
                result = run_task(task, params, output)
                if not isinstance(result, dict):
                    raise ValueError(f"{task} returned a non-object result")
                write_json(output / "result.json", result)
                attempt.update(status="complete", result=result, output_signature=tree_signature(output))
            results[name] = result
        except KeyboardInterrupt:
            if attempt is not None:
                attempt.update(status="interrupted", finished_at=now())
                write_json(state_path, state)
            raise
        except Exception as exc:
            if attempt is None:
                output = root / "stages" / name / uuid.uuid4().hex[:12]
                output.mkdir(parents=True)
                attempt = {"task": task, "started_at": now(), "output_directory": str(output)}
                records.append(attempt)
            (output / "error.log").write_text(traceback.format_exc(), encoding="utf-8")
            attempt.update(status="failed", error=str(exc), finished_at=now())
            write_json(state_path, state)
            raise RuntimeError(f"{name} failed: {exc}. Details: {output / 'error.log'}") from exc
        attempt["finished_at"] = now()
        write_json(state_path, state)
    return results


def add_operation_options(command):
    command.add_argument("--operation-log", type=Path, help="Shared workflow JSONL operation log")
    command.add_argument("--reason", help="Reason for running or for changing the parameters")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for task in MODULES:
        command = commands.add_parser(task)
        command.add_argument("--params", type=Path, required=True, help="JSON task parameters")
        command.add_argument("--run-dir", type=Path, required=True)
        command.add_argument("--previous-run-dir", type=Path, help="Prior run of this task in a different directory")
        add_operation_options(command)
        if task == "flag-line":
            command.add_argument("--dry-run", action="store_true", help="Validate and preview without writing a flagged MS")
    run = commands.add_parser("run")
    run.add_argument("--plan", type=Path, required=True, help="Ordered JSON stage plan")
    run.add_argument("--run-dir", type=Path, required=True)
    add_operation_options(run)
    resume = commands.add_parser("resume")
    resume.add_argument("--run-dir", type=Path, required=True)
    resume.add_argument("--plan", type=Path, help="Optional revised plan; keep stable stage IDs for reuse")
    add_operation_options(resume)
    commands.add_parser("status").add_argument("--run-dir", type=Path, required=True)
    record = commands.add_parser("record-operation", help="Append an agent operation from a JSON object")
    record.add_argument("--operation-log", type=Path, required=True)
    record.add_argument("--event", type=Path, required=True, help="JSON file containing one operation")
    args = parser.parse_args()
    if args.command == "record-operation":
        try:
            append_operation(args.operation_log, read_json(args.event))
        except (OSError, ValueError) as exc:
            parser.exit(1, f"{exc}\n")
        return 0

    root = args.run_dir.resolve()
    state_path = root / "run.json"
    try:
        if args.command == "status":
            state = read_json(state_path)
            report = {}
            for stage in state["plan"]["stages"]:
                attempts = state["stages"].get(stage["id"], [])
                report[stage["id"]] = attempts[-1] if attempts else {"status": "pending"}
            print(json.dumps(report, indent=2))
            return 0
        operation_log = args.operation_log.resolve() if args.operation_log is not None else None
        if args.reason is not None and not args.reason.strip():
            raise ValueError("--reason must be nonempty")
        with run_lock(root):
            if args.command == "resume":
                state = read_json(state_path)
                if args.plan is not None:
                    plan_path = args.plan.resolve()
                    plan = read_json(plan_path)
                    check_plan(plan)
                    state.update(plan=plan, input_directory=str(plan_path.parent))
            else:
                if state_path.exists():
                    raise ValueError(f"Run directory already initialized; use resume: {root}")
                if args.command == "run":
                    plan_path = args.plan.resolve()
                    plan, base = read_json(plan_path), plan_path.parent
                else:
                    params_path = args.params.resolve()
                    params = read_json(params_path)
                    if args.command == "flag-line" and args.dry_run and isinstance(params, dict):
                        params["dry_run"] = True
                    plan = {"stages": [{"id": args.command, "task": args.command, "params": params}]}
                    if args.previous_run_dir is not None:
                        plan["stages"][0]["previous_run_dir"] = str(args.previous_run_dir.resolve())
                    base = params_path.parent
                check_plan(plan)
                state = {"plan": plan, "input_directory": str(base), "stages": {}}
            if operation_log is not None:
                if args.reason is None and any(not stage.get("reason") for stage in state["plan"]["stages"]):
                    raise ValueError("Supply --reason or a reason in each plan stage when using --operation-log")
                operation_log.parent.mkdir(parents=True, exist_ok=True)
                operation_log.touch(exist_ok=True)
            if args.command != "resume" or args.plan is not None:
                write_json(state_path, state)
            results = perform(root, state, operation_log, args.reason)
        print(json.dumps(results, indent=2))
        return 0
    except (OSError, TypeError, ValueError, RuntimeError) as exc:
        print(str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
