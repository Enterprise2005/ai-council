"""Minimal OS-level run lease.

Owns only ``execution.lock`` (never unlinked or truncated) and
``execution-owner.json``. The OS lock is the only source of truth for an
active run; the owner file is a diagnostic record.
"""
from __future__ import annotations

import errno
import functools
import inspect
import json
import os
import re
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

if os.name == "nt":
    import msvcrt
else:
    import fcntl

LOCK_NAME = "execution.lock"
OWNER_NAME = "execution-owner.json"
CONFLICT_ERRNOS = frozenset({errno.EACCES, errno.EAGAIN, errno.EDEADLK})
_local = threading.local()


class FileLockBusyError(OSError):
    """The lock exists and is held by another owner."""


def _held():
    held = getattr(_local, "held", None)
    if held is None:
        held = {}
        _local.held = held
    return held


def _key(run_directory):
    return os.path.normcase(os.path.abspath(str(run_directory)))


def _acquire(handle):
    handle.seek(0)
    if os.name == "nt":
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)


def _release(handle):
    try:
        if os.name == "nt":
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass


def _open_lock(run_directory):
    fd = os.open(str(Path(run_directory) / LOCK_NAME), os.O_RDWR | os.O_CREAT, 0o600)
    return os.fdopen(fd, "r+b")


@contextmanager
def file_lock(path: Path):
    """A persistent lock file whose ownership is released by the OS on exit."""
    with os.fdopen(os.open(str(path), os.O_RDWR | os.O_CREAT, 0o600), "r+b") as handle:
        try:
            _acquire(handle)
        except OSError as error:
            if error.errno in CONFLICT_ERRNOS:
                raise FileLockBusyError(*error.args) from error
            raise
        try:
            yield
        finally:
            _release(handle)


def _write_owner(run_directory, info):
    with open(Path(run_directory) / OWNER_NAME, "w", encoding="utf-8") as handle:
        json.dump(info, handle, sort_keys=True)
        handle.flush()
        os.fsync(handle.fileno())


@contextmanager
def run_lease(run_directory):
    """Hold the OS run lock for one run directory and yield owner info."""
    run_dir = Path(run_directory)
    if not run_dir.exists():
        raise FileNotFoundError(f"run directory does not exist: {run_dir}")
    if not run_dir.is_dir():
        raise NotADirectoryError(f"run directory is not a directory: {run_dir}")
    key = _key(run_dir)
    held = _held()
    record = held.get(key)
    if record is not None:
        record["depth"] += 1
        try:
            yield dict(record["info"])
        finally:
            record["depth"] -= 1
        return
    handle = _open_lock(run_dir)
    try:
        _acquire(handle)
    except OSError as exc:
        handle.close()
        if exc.errno in CONFLICT_ERRNOS:
            raise RuntimeError(f"run lease already held: {run_dir}") from exc
        raise
    info = {
        "pid": os.getpid(),
        "token": uuid.uuid4().hex,
        "startedAt": datetime.now(timezone.utc).isoformat(),
    }
    try:
        _write_owner(run_dir, info)
    except OSError as exc:
        _release(handle)
        handle.close()
        raise RuntimeError(f"could not write {OWNER_NAME}: {exc}") from exc
    held[key] = {"handle": handle, "info": info, "depth": 1}
    try:
        yield dict(info)
    finally:
        record = held.get(key)
        if record is not None and record["handle"] is handle:
            record["depth"] -= 1
            if record["depth"] <= 0:
                del held[key]
                _release(handle)
                handle.close()


def is_run_active(run_directory):
    """True if the lease is held, False if free, None if absent or unknown."""
    run_dir = Path(run_directory)
    if _key(run_dir) in _held():
        return True
    lock_path = run_dir / LOCK_NAME
    try:
        if not lock_path.exists():
            return None
    except OSError:
        return None
    try:
        fd = os.open(str(lock_path), os.O_RDWR)
    except OSError:
        return None
    handle = os.fdopen(fd, "r+b")
    try:
        _acquire(handle)
    except OSError as exc:
        handle.close()
        return True if exc.errno in CONFLICT_ERRNOS else None
    try:
        _release(handle)
    finally:
        handle.close()
    return False


def _pid_alive(pid):
    """Unknown is deliberately different from proof that an old owner exited."""
    if not 0 < pid <= 0xffffffff:
        return None
    if os.name == 'nt':
        import ctypes
        from ctypes import wintypes
        api = ctypes.WinDLL('kernel32', use_last_error=True)
        api.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        api.OpenProcess.restype = wintypes.HANDLE
        api.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        api.WaitForSingleObject.restype = wintypes.DWORD
        api.CloseHandle.argtypes = [wintypes.HANDLE]
        api.CloseHandle.restype = wintypes.BOOL
        handle = api.OpenProcess(0x100000, False, pid)  # SYNCHRONIZE, never terminate.
        if not handle:
            return False if ctypes.get_last_error() == 87 else None
        try:
            status = api.WaitForSingleObject(handle, 0)
            return True if status == 258 else False if status == 0 else None
        finally:
            api.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return None
    return True


@contextmanager
def creation_lease(app_root):
    """OS lease plus a compatibility marker that still blocks older writers."""
    root = Path(app_root)
    lease_directory = root / '.runtime' / 'creation-lease'
    lease_directory.mkdir(parents=True, exist_ok=True)
    if _key(lease_directory) in _held():
        raise RuntimeError('当前线程已在创建项目，拒绝嵌套创建')
    with run_lease(lease_directory) as owner:
        marker = root / '.execution.lock'
        content = json.dumps({'protocol': 'creation-lease-v1', **owner})
        try:
            with marker.open('x', encoding='utf-8') as handle:
                handle.write(content)
        except FileExistsError:
            if marker.is_symlink() or getattr(marker, 'is_junction', lambda: False)() or not marker.is_file() or marker.stat().st_nlink != 1:
                raise RuntimeError('旧创建锁路径不安全，拒绝接管')
            with marker.open('r', encoding='utf-8') as handle:
                previous = handle.read(4097)
            try:
                data = json.loads(previous)
            except ValueError:
                data = None
            managed = isinstance(data, dict) and data.get('protocol') == 'creation-lease-v1'
            if not managed:
                match = re.fullmatch(r'pid=([0-9]{1,10})\r?\nrun=[^\r\n]*\r?\n?', previous)
                if not match or _pid_alive(int(match[1])) is not False:
                    raise RuntimeError('旧创建锁对应进程仍存活或无法确认，请保留记录并先核实旧进程已退出')
            if marker.read_text(encoding='utf-8') != previous:
                raise RuntimeError('旧创建锁发生变化，拒绝接管')
            _atomic_write_text(marker, content)
        try:
            yield owner
        finally:
            # Never delete a replacement marker belonging to another writer.
            try:
                if marker.read_text(encoding='utf-8') == content:
                    marker.unlink()
            except OSError:
                pass


ACTIVE_STATUSES = frozenset({"executing", "modifying", "running"})
GUARD_NAME = "execution-guard-state.json"
MANIFEST_NAME = "manifest.json"
CONTEXT_NAME = "execution-context.json"
MANUAL_TAKEOVER_LOG = "manual-takeovers.jsonl"
STATE_MANAGED = "managed"
STATE_AMBIGUOUS = "ambiguous"
ORIGIN_AUTOMATIC = "automatic"
ORIGIN_UNKNOWN = "unknown"
ORIGIN_ASSISTED = "assisted"
NEW_RUN_STATUSES = frozenset({"approved", "awaiting_approval"})


def execution_status(run_directory, status):
    """A free lock proves interruption only for runs managed by this protocol."""
    if status not in ACTIVE_STATUSES:
        return status
    active = is_run_active(run_directory)
    if active is True:
        return status
    try:
        marker = _read_guard_state(run_directory)
    except (OSError, ValueError):
        marker = None
    return "interrupted" if active is False and marker and marker.get("state") == STATE_MANAGED else "unconfirmed"


def validate_run_plan(run_directory, spec, *, resume=False):
    """Legacy writers have no trusted resume checkpoint; never replay them."""
    manifest, state = _read_manifest(run_directory)
    if state != "ok" or not isinstance(manifest, dict):
        raise ValueError("运行 manifest 无法读取，拒绝实施")
    if not resume and manifest.get("status") != "awaiting_approval":
        raise ValueError("运行不处于待批准状态，拒绝首次实施")
    if not spec.tasks:
        if resume or (Path(run_directory) / "execution-context.json").exists():
            raise ValueError("旧无任务方案不支持恢复或重复实施；保留已有结果，请建立含任务的新方案")
        if manifest.get("requiresTaskPlan") is True:
            raise ValueError("新方案必须包含至少一个实施任务")


def _lock_present(run_dir):
    """Fail closed: an unreadable lock path counts as present."""
    try:
        return (Path(run_dir) / LOCK_NAME).exists()
    except OSError:
        return True


def _guard_path(run_dir):
    return Path(run_dir) / GUARD_NAME


def cleanup_temporary(path):
    """Do not let failure to remove our temporary file hide the write failure."""
    import sys
    original = sys.exception()
    try:
        Path(path).unlink(missing_ok=True)
    except OSError as error:
        if original is None:
            raise
        original.add_note('临时文件清理失败：' + type(error).__name__)


_atomic_publish_lock = threading.Lock()


def _replace_file(source, target):
    # Windows scanners can briefly hold the previous record open.
    for attempt in range(4):
        try:
            return os.replace(source, target)
        except PermissionError as error:
            if os.name != 'nt' or getattr(error, 'winerror', None) not in (5, 32, 33) or attempt == 3:
                raise
            time.sleep(0.05 * (attempt + 1))


def _atomic_write_text(path, text):
    """Write text atomically; raises OSError when the file cannot be saved."""
    path = Path(path)
    temporary = path.with_name(f".{path.name}.tmp-{uuid.uuid4().hex}")
    try:
        with open(temporary, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        with _atomic_publish_lock:
            _replace_file(temporary, path)
    finally:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass


def _read_json(path):
    """Return (data, state) with state missing, unreadable or ok."""
    try:
        raw = Path(path).read_text(encoding="utf-8")
    except FileNotFoundError:
        return None, "missing"
    except (OSError, UnicodeError):
        return None, "unreadable"
    try:
        return json.loads(raw), "ok"
    except (ValueError, TypeError, RecursionError):
        return None, "unreadable"


def _read_guard_state(run_dir):
    """Return the managed/ambiguous protocol marker, failing closed when invalid."""
    data, state = _read_json(_guard_path(run_dir))
    if state == "missing":
        return None
    if state == "ok" and isinstance(data, dict):
        if data.get("state") in (STATE_MANAGED, STATE_AMBIGUOUS):
            return data
    return {"state": STATE_AMBIGUOUS}


def _write_guard_state(run_dir, marker_state, status=None, origin=None):
    """Persist the protocol marker; returns True only when it was saved."""
    payload = {"state": marker_state, "status": status}
    if marker_state == STATE_AMBIGUOUS:
        payload["reason"] = "旧记录没有运行锁却仍标记为执行中，无法确认旧运行进程已经结束"
    if origin is not None:
        payload["origin"] = origin
    payload["recordedAt"] = datetime.now(timezone.utc).isoformat()
    try:
        _atomic_write_text(
            _guard_path(run_dir),
            json.dumps(payload, ensure_ascii=False, indent=2),
        )
    except OSError:
        return False
    return True


def _read_manifest(run_dir):
    """Return (manifest, state) with state missing, unreadable or ok."""
    data, state = _read_json(Path(run_dir) / MANIFEST_NAME)
    if state == "ok" and not isinstance(data, dict):
        return None, "unreadable"
    return data, state


def _context_origin(run_dir):
    """Origin recorded in execution-context.json; None when the file is absent."""
    data, state = _read_json(Path(run_dir) / CONTEXT_NAME)
    if state == "missing":
        return None
    if state != "ok" or not isinstance(data, dict):
        return ORIGIN_UNKNOWN
    origin = data.get("origin")
    if origin in (ORIGIN_AUTOMATIC, ORIGIN_ASSISTED, ORIGIN_UNKNOWN):
        return origin
    return ORIGIN_UNKNOWN


def _manifest_mode(manifest):
    """Known executionMode already recorded in the manifest, if any."""
    if not isinstance(manifest, dict):
        return None
    mode = manifest.get("executionMode")
    if isinstance(mode, str):
        mode = mode.strip().lower()
        if mode in (ORIGIN_AUTOMATIC, ORIGIN_ASSISTED):
            return mode
    return None


def _resolve_origin(run_dir, manifest, default):
    """Managed marker origin; an assisted record is never downgraded."""
    context_origin = _context_origin(run_dir)
    mode = _manifest_mode(manifest)
    if context_origin == ORIGIN_ASSISTED or mode == ORIGIN_ASSISTED:
        return ORIGIN_ASSISTED
    if context_origin is not None:
        return context_origin
    if mode is not None:
        return mode
    return default


def _classify_record(run_dir):
    """Classify a run without a managed marker as (kind, status, manifest).

    kind is ``new`` for legitimate new runs, ``active``/``unreadable`` for
    legacy records that must always be refused, and ``legacy`` otherwise.
    """
    manifest, state = _read_manifest(run_dir)
    if state == "unreadable":
        return "unreadable", None, None
    if state == "missing":
        return "new", None, None
    status = str(manifest.get("status", ""))
    if status in ACTIVE_STATUSES:
        return "active", status, manifest
    if status in NEW_RUN_STATUSES:
        return "new", status, manifest
    return "legacy", status, manifest


def _takeover_message(run_dir, status):
    status = status or "unknown"
    return (
        f"运行目录 {run_dir} 没有运行锁，但 manifest 状态仍为 {status}，"
        "无法确认旧运行进程是否已经结束。请先人工确认旧运行进程确已停止，"
        "再调用 record_manual_takeover 记录 manual_takeover 及原因"
        "（legacy unknown 状态请传 confirmed_stopped=True）；"
        "在此之前拒绝自动续接。"
    )


def _mark_stale_parallel_tasks(run_directory):
    """Mark leftover running tasks interrupted, keeping prior state and reason."""
    path = Path(run_directory) / "parallel-tasks.json"
    if not path.is_file():
        return False
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return False
    if not isinstance(data, dict):
        return False
    now = datetime.now(timezone.utc).isoformat()
    marked = False
    tasks = data.get("tasks")
    if isinstance(tasks, dict):
        for task in tasks.values():
            if isinstance(task, dict) and task.get("status") == "running":
                task["previousStatus"] = "running"
                task["status"] = "interrupted"
                task["interruptedReason"] = "上一次运行未持锁即中断，本次取得运行锁时标记"
                task["interruptedAt"] = now
                marked = True
    if data.get("status") == "running":
        data["previousStatus"] = "running"
        data["status"] = "interrupted"
        data["interruptedAt"] = now
        marked = True
    if not marked:
        return False
    temporary = path.with_name(f".{path.name}.tmp-{uuid.uuid4().hex}")
    try:
        temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(temporary, path)
    except OSError:
        return False
    finally:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass
    return True


def guard_run(function):
    """Acquire the OS run lease before any checkpoint, approval or source access."""
    signature = inspect.signature(function)

    @functools.wraps(function)
    def guarded(*args, **kwargs):
        bound = signature.bind(*args, **kwargs)
        run_directory = bound.arguments.get("run_directory")
        if run_directory is None:
            context = bound.arguments.get("context")
            if isinstance(context, dict):
                run_directory = context.get("run_directory")
        if run_directory is None:
            raise ValueError("guard_run 无法确定 run_directory，拒绝执行")
        run_dir = Path(run_directory)
        nested = _key(run_dir) in _held()
        if not nested:
            state = _read_guard_state(run_dir)
            if state is not None and state.get("state") == STATE_AMBIGUOUS:
                raise RuntimeError(_takeover_message(run_dir, state.get("status")))
        with run_lease(run_dir):
            if not nested:
                state = _read_guard_state(run_dir)
                if state is not None and state.get("state") == STATE_AMBIGUOUS:
                    raise RuntimeError(_takeover_message(run_dir, state.get("status")))
                if state is None:
                    kind, status, manifest = _classify_record(run_dir)
                    if kind in ("active", "unreadable"):
                        # The legacy record itself decides the refusal, so a
                        # failed marker write can never unlock a retry.
                        _write_guard_state(run_dir, STATE_AMBIGUOUS, status=status)
                        raise RuntimeError(_takeover_message(run_dir, status))
                    default = ORIGIN_AUTOMATIC if kind == "new" else ORIGIN_UNKNOWN
                    origin = _resolve_origin(run_dir, manifest, default)
                    _write_guard_state(
                        run_dir, STATE_MANAGED, status=status, origin=origin
                    )
                _mark_stale_parallel_tasks(run_dir)
            return function(*args, **kwargs)

    return guarded


def _takeover_needs_confirmation(state, kind):
    """True when a legacy or ambiguous record needs proof the old run stopped."""
    if state is not None and state.get("state") == STATE_MANAGED:
        return False
    if state is not None:
        return True
    return kind in ("active", "unreadable")


def _append_manual_takeover(run_dir, entry):
    """Append one record to the takeover journal, never to the hash audit."""
    path = Path(run_dir) / MANUAL_TAKEOVER_LOG
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, ensure_ascii=False, sort_keys=True) + "\n")
        handle.flush()
        os.fsync(handle.fileno())


def execution_outcome(run_directory, verified):
    """Record the verified execution outcome for a run; no lease is acquired."""
    manifest, state = _read_manifest(run_directory)
    if state != "ok" or not isinstance(manifest, dict):
        raise RuntimeError("execution outcome requires a readable manifest: %s" % state)
    marker = _read_guard_state(run_directory) or {}
    origin = marker.get("origin")
    mode = "unknown"
    if manifest.get("executionMode") == "assisted" or origin == "assisted":
        mode = "assisted"
    elif marker.get("state") == "managed" and origin == "automatic":
        mode = "automatic"
    actual = verified is True
    success = actual and mode == "automatic"
    manifest.update(executionMode=mode, machineVerified=actual, automaticSuccess=success)
    _atomic_write_text(Path(run_directory) / "manifest.json", json.dumps(manifest))
    return {"verified": actual, "executionMode": mode, "automaticSuccess": success}


def record_manual_takeover(run_directory, reason, *, actor="chair", confirmed_stopped=False):
    """Record a human takeover and keep the run resumable as an assisted run.

    approval.json, execution-context.json and execution-checkpoint.json are
    never rewritten. The manifest is saved first and only after that succeeds
    is the managed protocol marker written.
    """
    run_dir = Path(run_directory)
    reason_text = "" if reason is None else str(reason).strip()
    actor_text = "" if actor is None else str(actor).strip()
    if not reason_text:
        raise ValueError("manual takeover reason must not be blank")
    if not actor_text:
        raise ValueError("manual takeover actor must not be blank")
    if not run_dir.exists():
        raise FileNotFoundError(f"run directory does not exist: {run_dir}")
    if not run_dir.is_dir():
        raise NotADirectoryError(f"run directory is not a directory: {run_dir}")
    with run_lease(run_dir):
        state = _read_guard_state(run_dir)
        kind, status, manifest = _classify_record(run_dir)
        if _takeover_needs_confirmation(state, kind) and not confirmed_stopped:
            raise RuntimeError(
                f"运行目录 {run_dir} 的旧运行状态无法确认已经停止（{status or 'unknown'}），"
                "拒绝记录接管；请人工核实旧进程确已退出后以 confirmed_stopped=True 重新调用。"
            )
        if kind == "unreadable":
            raise RuntimeError(
                f"运行目录 {run_dir} 的 {MANIFEST_NAME} 无法读取，拒绝记录接管"
            )
        if manifest is None:
            manifest = {}
        now = datetime.now(timezone.utc).isoformat()
        previous_status = None
        current_status = str(manifest.get("status", ""))
        if current_status in ACTIVE_STATUSES:
            previous_status = current_status
            manifest["previousStatus"] = current_status
            manifest["status"] = "interrupted"
        manifest["executionMode"] = ORIGIN_ASSISTED
        manifest["automaticSuccess"] = False
        manifest["manualTakeover"] = {
            "actor": actor_text,
            "reason": reason_text,
            "time": now,
        }
        try:
            _atomic_write_text(
                run_dir / MANIFEST_NAME,
                json.dumps(manifest, ensure_ascii=False, indent=2),
            )
        except OSError as exc:
            raise RuntimeError(
                f"运行目录 {run_dir} 的 {MANIFEST_NAME} 保存失败，接管未记录：{exc}"
            ) from exc
        _append_manual_takeover(
            run_dir,
            {
                "actor": actor_text,
                "reason": reason_text,
                "time": now,
                "previousStatus": previous_status,
                "confirmedStopped": bool(confirmed_stopped),
            },
        )
        if not _write_guard_state(
            run_dir, STATE_MANAGED, status=manifest.get("status"), origin=ORIGIN_ASSISTED
        ):
            raise RuntimeError(
                f"接管 manifest 已保存，但 {GUARD_NAME} 写入失败，请修复后重新接管"
            )
