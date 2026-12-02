"""Durable, bounded DSH consultations independent of the MCP connection."""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from .adapters import _parse_json_lines, _redact_sensitive, run_dsh
from .execution import _write_json
from .execution_state import FileLockBusyError, file_lock
from .settings import load_settings

APP_ROOT = Path(__file__).resolve().parents[1]
ACTIVE = {'queued', 'running'}


def write_json(path, value):
    deadline = time.monotonic() + 2
    while True:
        try:
            _write_json(path, value)
            return
        except PermissionError:
            # Windows readers can briefly deny replacement of an open file.
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.02)


@contextmanager
def wait_lock(path):
    deadline = time.monotonic() + 5
    while True:
        lock = file_lock(path)
        try:
            lock.__enter__()
            break
        except FileLockBusyError:
            if time.monotonic() >= deadline:
                raise RuntimeError('Submission busy; retry with the same request_id') from None
            time.sleep(0.05)
    try:
        yield
    finally:
        lock.__exit__(None, None, None)


def now():
    return datetime.now(timezone.utc).isoformat()


def redact(text):
    text = _redact_sensitive(str(text))
    text = re.sub(r'\bghp_[A-Za-z0-9_-]{8,}', '[REDACTED]', text)
    return re.sub(r'''(?i)(\b(?:AUTH_TOKEN|ACCESS_TOKEN|PASSWORD)["']?\s*[=:]\s*)(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[^\s,;"']+)''',
                  r'\1[REDACTED]', text)


def runs_root():
    return Path(os.environ.get('AI_COUNCIL_RUNS_ROOT', str(APP_ROOT / 'runs'))).resolve()


def job_directory(task_id):
    if not isinstance(task_id, str) or not re.fullmatch(r'mcp-job-[0-9a-f]{64}', task_id):
        raise ValueError('Invalid task_id')
    root = runs_root()
    name = json.loads((root / ('.' + task_id + '.json')).read_text(encoding='utf-8'))['directory']
    if not isinstance(name, str) or not re.fullmatch(r'\d{8}-\d{6}-' + re.escape(task_id), name):
        raise ValueError('Invalid job history directory')
    path = root / name
    if path.is_symlink() or path.is_junction():
        raise ValueError('Job directory must not be a link')
    return path


def read_manifest(directory):
    return json.loads((directory / 'manifest.json').read_text(encoding='utf-8'))


def inspect_state(directory):
    manifest = read_manifest(directory)
    alive = False
    if manifest['status'] in ACTIVE:
        try:
            with file_lock(directory / 'worker.lock'):
                # A newly spawned worker needs a short bootstrap window.
                age = time.time() - datetime.fromisoformat(manifest['createdAt']).timestamp()
                if manifest.get('workerPid') or age > 10:
                    manifest = read_manifest(directory)
                    if manifest['status'] in ACTIVE:
                        manifest.update(status='interrupted', phase='interrupted', endedAt=now(),
                            error='Worker exited without a final result. No automatic retry was started.')
                        write_json(directory / 'manifest.json', manifest)
        except FileLockBusyError:
            alive = True
    return manifest, alive


def get_job(task_id):
    directory = job_directory(task_id)
    manifest, alive = inspect_state(directory)
    value = {key: manifest.get(key) for key in ('status', 'phase', 'createdAt', 'startedAt',
        'endedAt', 'heartbeatAt', 'lastOutputAt', 'outputBytes', 'timeoutSeconds', 'sessionId', 'error')}
    value.update(taskId=task_id, runDirectory=str(directory), workerAlive=alive,
                 elapsedSeconds=round((datetime.fromisoformat(manifest['endedAt']).timestamp()
                    if manifest.get('endedAt') else time.time())-
                    datetime.fromisoformat(manifest['createdAt']).timestamp(), 2))
    if manifest['status'] == 'completed':
        value.update(json.loads((directory / 'result.json').read_text(encoding='utf-8')))
    if manifest['status'] in ACTIVE and (directory / 'cancel.requested').exists():
        value['phase'] = 'cancelling'
    return value


def validate_request(args):
    allowed = {'request_id', 'prompt', 'context', 'project_path', 'session_id', 'timeout_seconds'}
    if not isinstance(args, dict) or args.keys() - allowed:
        raise ValueError('Invalid consultation arguments')
    for key in ('request_id', 'prompt'):
        if not isinstance(args.get(key), str) or not args[key].strip():
            raise ValueError(key + ' must be a non-empty string')
    if len(args['request_id']) > 128:
        raise ValueError('request_id exceeds 128 characters')
    for key in ('context', 'project_path', 'session_id'):
        if key in args and not isinstance(args[key], str):
            raise ValueError(key + ' must be a string')
    timeout = args.get('timeout_seconds', 900)
    if type(timeout) is not int or not 10 <= timeout <= 1800:
        raise ValueError('timeout_seconds must be an integer between 10 and 1800')
    if sum(len(str(value).encode('utf-8')) for value in args.values()) > 1024 * 1024:
        raise ValueError('Consultation input exceeds 1 MiB')
    return {**args, 'timeout_seconds': timeout}


def start_job(args):
    request = validate_request(args)
    root = runs_root()
    root.mkdir(parents=True, exist_ok=True)
    task_id = 'mcp-job-' + hashlib.sha256(request['request_id'].encode('utf-8')).hexdigest()
    index = root / ('.' + task_id + '.json')
    fingerprint = hashlib.sha256(json.dumps(args, sort_keys=True).encode('utf-8')).hexdigest()
    with wait_lock(root / '.council-submit.lock'):
        if index.exists():
            directory = job_directory(task_id)
            previous = read_manifest(directory)
            if previous.get('requestSha256') != fingerprint:
                raise ValueError('request_id already belongs to different consultation inputs; use a new request_id')
        else:
            request['reasoningEffort'] = load_settings()[0].dsh_reasoning_effort
            directory = root / (datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S-') + task_id)
            directory.mkdir()
            manifest = dict(version=7, source='mcp', tool='start_dsh', mode='consultation',
                createdAt=now(), project=request.get('project_path', ''), status='queued',
                phase='starting_worker', sessionId=request.get('session_id'), stages={},
                timeoutSeconds=request['timeout_seconds'], requestSha256=fingerprint, outputBytes=0)
            write_json(directory / 'manifest.json', manifest)
            (directory / 'goal.md').write_text(redact(request['prompt']), encoding='utf-8')
            (directory / 'context.md').write_text(redact(request.get('context','')), encoding='utf-8')
            write_json(index, {'directory':directory.name})
            try:
                flags = (subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP) if os.name == 'nt' else 0
                child = subprocess.Popen([sys.executable, '-X', 'utf8', '-B', '-m',
                    'core.council_jobs', 'worker', task_id], cwd=APP_ROOT,
                    stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    creationflags=flags, start_new_session=os.name != 'nt')
                # Pass unredacted model input through a pipe, never a durable request file.
                with child.stdin:
                    child.stdin.write(json.dumps(request).encode('utf-8'))
            except Exception:
                manifest.update(status='failed', phase='failed', endedAt=now(), error='Could not start consultation worker')
                write_json(directory / 'manifest.json', manifest)
                raise
    return get_job(task_id)


def cancel_job(task_id):
    directory = job_directory(task_id)
    if read_manifest(directory)['status'] in ACTIVE:
        (directory / 'cancel.requested').touch(exist_ok=True)
    return get_job(task_id)


def worker(task_id, request):
    directory = job_directory(task_id)
    with wait_lock(directory / 'worker.lock'):
        state = read_manifest(directory)
        if state['status'] not in ACTIVE:
            return
        state['workerPid'] = os.getpid()
        cancel = threading.Event()
        stopped = threading.Event()
        monitor_error = None
        mutex = threading.RLock()
        deadline = time.monotonic() + max(0, request['timeout_seconds'] -
            (time.time()-datetime.fromisoformat(state['createdAt']).timestamp()))

        def save():
            state['heartbeatAt'] = now()
            write_json(directory / 'manifest.json', state)

        def monitor():
            nonlocal monitor_error
            try:
                while not stopped.wait(0.5):
                    if (directory / 'cancel.requested').exists():
                        cancel.set()
                    with mutex:
                        save()
            except Exception as error:
                monitor_error = 'Progress recording failed; consultation stopped: ' + redact(str(error))
                cancel.set()

        def on_log(channel, line):
            with mutex:
                state['lastOutputAt'] = now()
                state['outputBytes'] += len(line.encode('utf-8'))
                state['phase'] = 'receiving_output'
                if channel == 'stdout':
                    for event in _parse_json_lines(line):
                        if event.get('type') == 'session':
                            state['sessionId'] = event.get('sessionId')

        watcher = threading.Thread(target=monitor, daemon=True)
        state['phase'] = 'waiting_for_slot'
        save()
        watcher.start()
        model_lock = None
        result = None
        model_started = None
        try:
            while model_lock is None:
                if (directory / 'cancel.requested').exists():
                    cancel.set()
                if cancel.is_set():
                    raise RuntimeError('Consultation cancelled before model launch')
                if time.monotonic() >= deadline:
                    raise TimeoutError('Consultation timed out while queued')
                candidate = file_lock(runs_root() / '.council-model.lock')
                try:
                    candidate.__enter__()
                    model_lock = candidate
                except FileLockBusyError:
                    cancel.wait(0.1)
            with mutex:
                state.update(status='running', phase='starting_model', startedAt=now())
                save()
            prompt = ('You are an independent advisory agent. Analyze only the supplied text. '
                'Do not modify files, run commands or invoke tools. Give concise actionable findings '
                'with evidence; do not restate the context. State coverage limits.\nREQUEST:\n'
                + request['prompt'] + '\nCONTEXT:\n' + request.get('context',''))
            model_started = time.monotonic()
            result = run_dsh(prompt, runtime_directory=APP_ROOT / '.runtime' / 'mcp-dsh',
                timeout_seconds=max(1, int(deadline-time.monotonic())), cancel_event=cancel,
                session_id=request.get('session_id'), reasoning_effort=request['reasoningEffort'], on_log=on_log)
            stopped.set()
            watcher.join()
            if monitor_error:
                raise RuntimeError(monitor_error)
            if cancel.is_set() or (directory / 'cancel.requested').exists():
                raise RuntimeError('Consultation cancelled')
            turn_end = next((event for event in reversed(_parse_json_lines(result.process.stdout))
                if event.get('type') == 'status' and event.get('phase') == 'turn_end'), {})
            answer = dict(answer=redact(result.text), sessionId=result.session_id,
                usage=result.usage, model=result.model, reason=turn_end.get('reason'))
            if len(json.dumps(answer).encode('utf-8')) > 7 * 1024 * 1024:
                raise ValueError('Consultation result exceeds the 7 MiB safety limit')
            write_json(directory / 'result.json', answer)
            (directory / 'answer.md').write_text(answer['answer'], encoding='utf-8')
            with mutex:
                state.update(status='completed', sessionId=result.session_id)
        except Exception as error:
            stopped.set()
            watcher.join()
            process = getattr(error, 'result', None)
            cancelled = cancel.is_set() or (directory / 'cancel.requested').exists()
            timed_out = isinstance(error, TimeoutError) or bool(getattr(process,'timed_out',False)) or time.monotonic() >= deadline
            message = monitor_error or redact(str(error))
            with mutex:
                state.update(status='failed' if monitor_error else 'cancelled' if cancelled else 'timed_out' if timed_out else 'failed', error=message)
            (directory / 'answer.md').write_text(message, encoding='utf-8')
        finally:
            stopped.set()
            watcher.join()
            if model_lock is not None:
                model_lock.__exit__(None, None, None)
            state.update(phase=state['status'], endedAt=now())
            state['stages']['consultation'] = dict(provider='DSH', status=state['status'],
                exitCode=0 if state['status']=='completed' else -1,
                durationSeconds=round(time.monotonic()-model_started,3) if model_started is not None else 0,
                usage=result.usage if result else None, model=result.model if result else None)
            save()


def main():
    if sys.argv[1] == 'worker':
        try:
            worker(sys.argv[2], json.load(sys.stdin))
        except Exception as error:
            directory = job_directory(sys.argv[2])
            with wait_lock(directory / 'worker.lock'):
                state = read_manifest(directory)
                if state['status'] in ACTIVE:
                    state.update(status='failed', phase='failed', endedAt=now(), error=redact(str(error)))
                    write_json(directory / 'manifest.json', state)
        return
    try:
        args = json.load(sys.stdin)
        command = sys.argv[1]
        if command == 'start':
            value = start_job(args)
        elif command in {'get','cancel'} and isinstance(args,dict) and set(args)=={'task_id'}:
            value = (get_job if command=='get' else cancel_job)(args['task_id'])
        else:
            raise ValueError('Invalid job command or arguments')
    except Exception as error:
        value = {'error':redact(str(error))}
    print(json.dumps(value, ensure_ascii=False), flush=True)


if __name__ == '__main__':
    main()
