"""Explicit loopback static previews; process handles never recovered from disk."""
import atexit
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import queue
import socket
import subprocess
import sys
import threading
import uuid


def _read_json(path):
    if path.is_symlink() or path.stat().st_size > 1024 * 1024:
        raise ValueError('记录路径或大小无效')
    try:
        value = json.loads(path.read_text(encoding='utf-8'))
    except (ValueError, RecursionError, UnicodeError):
        raise ValueError('记录损坏') from None
    if not isinstance(value, dict):
        raise ValueError('记录必须为对象')
    return value


def workspace_paths(run_directory, *, runs_root=None):
    """Only fixed locations in the selected local run; never follow model paths."""
    if run_directory is None:
        return []
    if os.name == 'nt' and str(run_directory).startswith(('\\\\', '//')):
        raise ValueError('仅支持本机运行目录')
    root = Path(runs_root or Path(__file__).resolve().parents[1] / 'runs').resolve()
    run = Path(run_directory).resolve(strict=True)
    if not run.is_dir() or not run.is_relative_to(root) or run == root:
        raise ValueError('请选择 runs 内的运行目录')
    result = [{'label': '运行证据目录', 'path': str(run), 'exists': True, 'preview': False}]
    # These are the production executor's fixed workspace and backup names.
    for name, label in [('staging', '临时工作区'), ('repository-backup.bundle', 'Git 备份（仅展示）'),
                        ('approved-change.patch', '冻结补丁（仅展示）')]:
        path = run / name
        if path.exists() and not path.is_symlink() and path.resolve().is_relative_to(run):
            result.append(dict(label=label, path=str(path.resolve()), exists=True,
                               preview=name == 'staging' and path.is_dir()))
    context = run / 'execution-context.json'
    if context.is_file():
        data = _read_json(context)
        target = data.get('target')
        if (isinstance(target, str) and Path(target).is_absolute()
                and not (os.name == 'nt' and target.startswith(('\\\\', '//')))):
            result.append(dict(label='项目原目录（记录值，需人工核实）', path=str(Path(target).resolve()),
                               exists=Path(target).is_dir(), preview=Path(target).is_dir()))
    checkpoint = run / 'execution-checkpoint.json'
    if checkpoint.is_file():
        from core.execution import _resume_staging
        data = _read_json(checkpoint)
        if data.get('merged') is not None:
            staging = _resume_staging(run)
            result.append(dict(label='执行隔离副本（现有检查点校验）', path=str(staging.resolve()),
                               exists=True, preview=True))
    return result


class PreviewServices:
    def __init__(self, directory=None):
        self.directory = Path(directory or Path(__file__).resolve().parents[1] / '.runtime' / 'preview-services')
        self.owned = {}
        atexit.register(self.close)

    def _write(self, record):
        from core.execution_state import _atomic_write_text
        self.directory.mkdir(parents=True, exist_ok=True)
        _atomic_write_text(self.directory / (record['id'] + '.json'), json.dumps(record, ensure_ascii=False))

    def list(self):
        records = []
        for path in sorted(self.directory.glob('*.json')):
            record = _read_json(path)
            if (type(record.get('schema_version')) is not int or record.get('schema_version') != 1 or record.get('id') != path.stem
                    or len(path.stem) != 32 or any(c not in '0123456789abcdef' for c in path.stem)
                    or record.get('host') != '127.0.0.1' or type(record.get('port')) is not int
                    or not 1024 <= record['port'] <= 65535
                    or not isinstance(record.get('directory'), str) or not Path(record['directory']).is_absolute()
                    or type(record.get('pid')) is not int or record['pid'] <= 0
                    or not isinstance(record.get('started_at'), str)
                    or not isinstance(record.get('owner_session'), str) or len(record['owner_session']) != 32
                    or record.get('status') not in ('running', 'stopped')
                    or not isinstance(record.get('log'), list)
                    or any(not isinstance(line, str) or len(line) > 500 for line in record['log'])
                    or record.get('url') != f"http://127.0.0.1:{record['port']}/"):
                raise ValueError('服务记录损坏，不能打开或停止')
            try:
                datetime.fromisoformat(record['started_at'])
            except ValueError:
                raise ValueError('服务启动时间损坏') from None
            item = self.owned.get(record['id'])
            record['status'] = ('running' if item[0].poll() is None else 'stopped') if item else (
                'stopped' if record.get('status') == 'stopped' else 'unconfirmed')
            records.append(record)
        return records

    def start(self, directory, *, port, confirmed=False):
        if confirmed is not True:
            raise ValueError('须明确确认目录、命令和本机文件可读范围')
        if type(port) is not int or not 1024 <= port <= 65535:
            raise ValueError('端口必须为 1024..65535')
        if os.name == 'nt' and str(directory).startswith(('\\\\', '//')):
            raise ValueError('仅支持本机预览目录')
        directory = Path(directory).resolve(strict=True)
        if not directory.is_dir():
            raise ValueError('预览目录不存在')
        # Probe with exclusive semantics on Windows; the child must also bind before READY.
        with socket.socket() as probe:
            if os.name == 'nt':
                probe.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            probe.bind(('127.0.0.1', port))
        record = dict(schema_version=1, id=uuid.uuid4().hex, host='127.0.0.1', port=port,
                      url=f'http://127.0.0.1:{port}/', directory=str(directory), status='starting',
                      started_at=datetime.now(timezone.utc).isoformat(), owner_session=uuid.uuid4().hex,
                      log=['用户确认启动内置静态预览；请求路径和环境值不写入日志。'])
        tree = None
        process = None
        try:
            flags = 0
            if os.name == 'nt':
                from core.process_tree import WindowsProcessTree
                tree = WindowsProcessTree()
                flags = subprocess.CREATE_NO_WINDOW | 0x00000004  # CREATE_SUSPENDED
            process = subprocess.Popen([sys.executable, '-I', str(Path(__file__).resolve()), str(directory), str(port)],
                                       cwd=directory, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                       stderr=subprocess.DEVNULL, creationflags=flags,
                                       env={key: os.environ[key] for key in ('SystemRoot', 'WINDIR') if key in os.environ})
            if tree:
                tree.attach(process)
            ready = queue.Queue()
            reader = threading.Thread(target=lambda: ready.put(process.stdout.readline()), daemon=True)
            reader.start()
            try:
                signal = ready.get(timeout=5)
            except queue.Empty:
                raise TimeoutError('预览服务未及时报告就绪，已请求清理') from None
            if signal.strip() != b'READY' or process.poll() is not None:
                raise OSError('预览服务启动失败；未接管该端口')
            record.update(pid=process.pid, status='running')
            record['log'].append('已完成本机端口绑定；进程句柄归本窗口管理。')
            self._write(record)
            self.owned[record['id']] = (process, tree, record)
            return dict(record)
        except BaseException:
            try:
                if tree:
                    tree.terminate()
            finally:
                if process and process.poll() is None:
                    process.kill()
                if process:
                    process.wait(timeout=5)
                    process.stdout.close()
            raise

    def stop(self, service_id):
        item = self.owned.get(service_id)
        if item is None:
            raise ValueError('本窗口未持有该服务句柄；禁止依据历史 PID 停止进程')
        process, tree, record = item
        if tree:
            tree.terminate()
        elif process.poll() is None:
            process.terminate()
        process.wait(timeout=5)
        process.stdout.close()
        record['status'] = 'stopped'
        record['log'].append('本窗口已停止自己持有的进程树。')
        self._write(record)
        del self.owned[service_id]

    def close(self):
        errors = []
        for service_id in list(self.owned):
            try:
                self.stop(service_id)
            except Exception as error:
                errors.append(error)
        if errors:
            raise errors[0]


def _serve(directory, port):
    from http.server import HTTPServer, SimpleHTTPRequestHandler
    from urllib.parse import unquote, urlsplit
    root = Path(directory).resolve(strict=True)

    class Handler(SimpleHTTPRequestHandler):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, directory=str(root), **kwargs)

        def log_message(self, *_args):
            pass  # Never persist client-supplied URLs, headers or request bodies.

        def send_head(self):
            parts = Path(unquote(urlsplit(self.path).path).replace('\\', '/')).parts
            target = Path(self.translate_path(self.path))
            if target.is_dir():
                for name in ('index.html', 'index.htm'):
                    index = target / name
                    if index.exists():
                        if index.is_symlink() or not index.resolve().is_relative_to(root):
                            self.send_error(403)
                            return None
                        break
            if (any(p.startswith('.') for p in parts if p not in ('/', '\\'))
                    or not target.resolve().is_relative_to(root)
                    or any(p.is_symlink() for p in [target, *target.parents] if p != root.parent)
                    or target.suffix.lower() in ('.pem', '.key', '.pfx', '.p12', '.bundle')
                    or target.name.lower() == 'settings.json'):
                self.send_error(403)
                return None
            return super().send_head()

        def list_directory(self, path):
            self.send_error(403, 'Directory listing disabled')
            return None

    class Server(HTTPServer):
        allow_reuse_address = False

        def server_bind(self):
            if os.name == 'nt':
                self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            super().server_bind()

    with Server(('127.0.0.1', int(port)), Handler) as server:
        print('READY', flush=True)
        server.serve_forever()


if __name__ == '__main__':
    _serve(sys.argv[1], sys.argv[2])
