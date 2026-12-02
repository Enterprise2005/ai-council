"""Manual handoff packages. Imported reports are evidence, never execution authority."""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path, PureWindowsPath
import re
import tempfile
import uuid
import os
import time

from .adapters import _redact_sensitive
from .task_writers import _contains_credentials


LIMITATIONS = [
    '任务自报不等于独立验证；导入不会执行命令或批准文件实施。',
    '仅检测常见凭据格式，不保证识别任意编码、运行时生成或未知机密。',
]
_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9_-]{0,63}\Z')
_RESERVED = re.compile(r'(con|prn|aux|nul|conin\$|conout\$|com[0-9¹²³]|lpt[0-9¹²³]) *(?:\.|$)', re.I)


MAX_REPORT_BYTES = 2 * 1024 * 1024


def _report_bytes(path):
    with Path(path).open('rb') as stream:
        raw = stream.read(MAX_REPORT_BYTES + 1)
    if len(raw) > MAX_REPORT_BYTES:
        raise ValueError('结果报告超过读取上限（2 MiB），请精简后再导入。')
    return raw


def _now():
    return datetime.now(timezone.utc).isoformat()


def _safe_text(text):
    safe = _redact_sensitive(text)
    # Check the unredacted input: replacing a value can leave a credential-shaped field.
    if _contains_credentials(text, 'handoff.txt') and safe == text:
        raise ValueError('发现敏感凭据，请移除后再导出或导入；不会保存原始凭据。')
    # Other credential types must not slip through alongside a recognized token.
    scrubbed = re.sub(r'(?i)(Bearer\s+)?\[REDACTED\]', '', safe)
    if _contains_credentials(scrubbed, 'handoff.txt'):
        raise ValueError('仍有敏感凭据，请移除后再导出或导入。')
    return safe


def _identifier(value):
    if not isinstance(value, str) or not _ID.fullmatch(value) or _RESERVED.match(value):
        raise ValueError('任务 ID 须为 1–64 位字母、数字、下划线或短横线，不能是 Windows 保留名。')
    if _safe_text(value) != value:
        raise ValueError('任务 ID 包含敏感内容，请调整 ID。')
    return value


def _relative(value):
    if not isinstance(value, str) or not value or value != value.strip():
        raise ValueError('负责路径必须为非空相对路径。')
    value = value.replace('\\', '/')
    if PureWindowsPath(value).drive or value.startswith('/'):
        raise ValueError('负责路径不能是绝对路径或驱动器路径。')
    parts = value.rstrip('/').split('/')
    for part in parts:
        if (not part or part in ('.', '..') or part.endswith((' ', '.'))
                or _RESERVED.match(part) or re.search(r'[<>:"|?*\x00-\x1f]', part)):
            raise ValueError('负责路径包含越界、歧义或 Windows 不支持的名称。')
    return '/'.join(parts)


def validate_tasks(tasks):
    """Return a normalized copy; no project files need to exist or be read."""
    if not isinstance(tasks, list) or not tasks:
        raise ValueError('请至少添加一个任务。')
    clean, ids, owned = [], set(), []
    for task in tasks:
        if not isinstance(task, dict):
            raise ValueError('任务格式应为对象。')
        item = {'id': _identifier(task.get('id'))}
        if item['id'].casefold() in ids:
            raise ValueError('任务 ID 重复（Windows 下不区分大小写）。')
        ids.add(item['id'].casefold())
        for field in ('title', 'instructions', 'acceptance'):
            text = task.get(field)
            if not isinstance(text, str) or not text.strip():
                raise ValueError('任务名称、说明和验收条件均不能为空。')
            item[field] = _safe_text(text)
        paths = task.get('owned_paths')
        if not isinstance(paths, list) or not paths:
            raise ValueError('每个任务至少填写一个负责路径。')
        item['owned_paths'] = []
        for path in paths:
            normalized = _relative(path)
            if _safe_text(normalized) != normalized:
                raise ValueError('负责路径含敏感内容，请调整路径。')
            key = normalized.casefold()
            if any(key == other or key.startswith(other + '/') or other.startswith(key + '/') for other in owned):
                raise ValueError('负责路径重叠（包括目录子路径及 Windows 大小写冲突），请调整。')
            owned.append(key)
            item['owned_paths'].append(normalized)
        dependencies = task.get('dependencies')
        if not isinstance(dependencies, list):
            raise ValueError('依赖应为任务 ID 列表。')
        item['dependencies'] = [_identifier(value) for value in dependencies]
        if len(set(item['dependencies'])) != len(item['dependencies']):
            raise ValueError('依赖重复。')
        clean.append(item)
    graph = {item['id']: item['dependencies'] for item in clean}
    for dependencies in graph.values():
        if any(value not in graph for value in dependencies):
            raise ValueError('依赖任务不存在；请按原始大小写填写 ID。')
    pending = set(graph)
    while pending:
        ready = {key for key in pending if not pending.intersection(graph[key])}
        if not ready:
            raise ValueError('任务依赖存在环。')
        pending.difference_update(ready)
    return clean


def render_task(task):
    """The same redacted text is used in preview and export."""
    return (f"# {task['id']}：{task['title']}\n\n"
            f"## 任务说明\n\n{task['instructions']}\n\n"
            '## 负责路径\n\n' + '\n'.join('- ' + path for path in task['owned_paths']) +
            f"\n\n## 验收条件\n\n{task['acceptance']}\n\n"
            f"## 依赖\n\n{', '.join(task['dependencies']) or '无'}\n\n"
            '只修改负责路径；跨任务冲突先协调。此交接单不授予执行或批准权限。\n'
            '任务单默认保留；仅在用户另行明确要求时删除。\n\n'
            '## 结果报告格式\n\n请在 UTF-8 Markdown 报告最开头填写：\n\n'
            f"```text\ntask_id: {task['id']}\nself_reported_status: completed\n```\n\n"
            '实际报告去掉上述代码围栏；状态可为 completed/partial/failed/blocked/cancelled/unknown。\n'
            '正文记录修改、验证命令、退出码、失败/跳过及未验证项。自报状态不是独立验收。\n')


def _publish_directory(staging, target):
    # Windows scanners can briefly hold a freshly written directory open.
    for attempt in range(4):
        if target.exists() or target.is_symlink():
            raise FileExistsError('输出目录已存在，拒绝覆盖。')
        try:
            return staging.rename(target)
        except PermissionError as error:
            if os.name != 'nt' or getattr(error, 'winerror', None) not in (5, 32, 33) or attempt == 3:
                raise
            time.sleep(0.05 * (attempt + 1))


def create_package(destination, tasks) -> dict:
    """Publish a new directory only after all files are written; never overwrite."""
    tasks = validate_tasks(tasks)
    target = Path(destination).absolute()
    if _safe_text(target.name) != target.name:
        raise ValueError('任务包目录名包含敏感内容，请调整名称。')
    if target.exists() or target.is_symlink():
        raise FileExistsError('输出目录已存在，请选择尚不存在的新目录。')
    if not target.parent.is_dir():
        raise ValueError('输出目录的上级目录不存在。')
    manifest = dict(schema_version=1, name=_safe_text(target.name), created_at=_now(),
                    tasks=tasks, limitations=LIMITATIONS.copy())
    with tempfile.TemporaryDirectory(prefix='.handoff-', dir=target.parent) as temporary:
        staging = Path(temporary) / 'package'
        staging.mkdir()
        (staging / 'manifest.json').write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding='utf-8')
        for task in tasks:
            (staging / f"task-{task['id']}.md").write_text(render_task(task), encoding='utf-8')
        index = f"# {manifest['name']}\n\n" + '\n'.join(
            f"- [{task['id']}：{task['title']}](task-{task['id']}.md)；依赖：{', '.join(task['dependencies']) or '无'}"
            for task in tasks)
        (staging / 'README.md').write_text(index + '\n\n' + '\n'.join(LIMITATIONS) + '\n任务单默认保留。\n', encoding='utf-8')
        (staging / 'results').mkdir()
        # Path.rename on Windows refuses an existing destination, including an empty directory.
        _publish_directory(staging, target)
    for task in manifest['tasks']:
        task.update(operation_status='exported', self_reported_status='unknown',
                    verification_status='unverified', evidence=[], limitations=LIMITATIONS.copy())
    return deepcopy(manifest)


def _read_json(path):
    try:
        value = json.loads(path.read_text(encoding='utf-8-sig'))
    except (OSError, UnicodeError, ValueError, RecursionError):
        raise ValueError('任务包或结果记录不可读、损坏或不是 UTF-8 JSON。') from None
    if not isinstance(value, dict):
        raise ValueError('任务包或结果记录应为 JSON 对象。')
    return value


def _package_root(path):
    path = Path(path).absolute()
    root = path.parent if path.name == 'manifest.json' else path
    if root.is_symlink() or root.is_junction():
        raise ValueError('任务包不能是链接或目录联接。')
    return root


def _plain_file(path):
    if path.is_symlink() or path.is_junction() or not path.is_file():
        raise ValueError('任务包证据缺失或为链接。')


def load_package(path) -> dict:
    root = _package_root(path)
    _plain_file(root / 'manifest.json')
    manifest = _read_json(root / 'manifest.json')
    if type(manifest.get('schema_version')) is not int or manifest['schema_version'] != 1:
        raise ValueError('不支持的任务包 schema_version。')
    tasks = validate_tasks(manifest.get('tasks'))
    name = manifest.get('name')
    if not isinstance(name, str) or not name.strip():
        raise ValueError('任务包缺少名称。')
    result_dir = root / 'results'
    if result_dir.is_symlink() or result_dir.is_junction() or not result_dir.is_dir():
        raise ValueError('结果目录缺失或为链接。')
    items = {task['id']: task for task in tasks}
    for task in tasks:
        _plain_file(root / f"task-{task['id']}.md")
        task.update(operation_status='exported', self_reported_status='unknown',
                    verification_status='unverified', evidence=[], limitations=LIMITATIONS.copy())
    for directory in sorted(result_dir.iterdir()):
        if directory.name.startswith('.'):
            continue
        if directory.is_symlink() or directory.is_junction() or not directory.is_dir():
            raise ValueError('结果证据目录格式不正确或为链接。')
        _plain_file(directory / 'record.json')
        record = _read_json(directory / 'record.json')
        if not isinstance(record.get('task_id'), str) or record['task_id'] not in items:
            raise ValueError('结果证据绑定了未知任务。')
        if (not isinstance(record.get('self_reported_status'), str)
                or not record['self_reported_status'].strip()
                or type(record.get('redacted')) is not bool
                or any(not isinstance(record.get(key), str) or not re.fullmatch(r'[0-9a-f]{64}', record[key])
                       for key in ('original_sha256', 'stored_sha256'))):
            raise ValueError('结果证据状态或哈希格式损坏。')
        expected = f'results/{directory.name}/report.md'
        if record.get('evidence_path') != expected:
            raise ValueError('结果证据路径不正确。')
        _plain_file(directory / 'report.md')
        raw = _report_bytes(directory / 'report.md')
        if hashlib.sha256(raw).hexdigest() != record.get('stored_sha256'):
            raise ValueError('结果证据哈希不匹配。')
        if not isinstance(record.get('imported_at'), str) or not record['imported_at']:
            raise ValueError('结果证据缺少导入时间。')
        try:
            if datetime.fromisoformat(record['imported_at']).utcoffset() is None:
                raise ValueError()
        except ValueError:
            raise ValueError('结果证据导入时间格式损坏。') from None
        record = {key: record[key] for key in ('task_id', 'imported_at', 'self_reported_status',
                  'original_sha256', 'stored_sha256', 'redacted', 'evidence_path')}
        record.update(verification_status='unverified', limitations=LIMITATIONS.copy())
        record['self_reported_status'] = _safe_text(record['self_reported_status'])
        items[record['task_id']]['evidence'].append(record)
    for task in tasks:
        if task['evidence']:
            task['evidence'].sort(key=lambda record: (datetime.fromisoformat(record['imported_at']), record['evidence_path']))
            task.update(operation_status='imported', self_reported_status=task['evidence'][-1]['self_reported_status'])
    return dict(schema_version=1, name=_safe_text(name), created_at=manifest.get('created_at'),
                tasks=tasks, limitations=LIMITATIONS.copy())


def _report_metadata(text):
    # shortcut: accepts explicit header metadata only, not arbitrary legacy Markdown inference.
    lines = text.lstrip('\ufeff').splitlines()
    headers = []
    for line in lines:
        if re.match(r'^(task_id|self_reported_status):', line):
            headers.append(line)
        elif line.strip():
            break
        else:
            break
    ids = [line.partition(':')[2].strip() for line in headers if line.startswith('task_id:')]
    statuses = [line.partition(':')[2].strip() for line in headers if line.startswith('self_reported_status:')]
    if len(ids) != 1 or len(statuses) > 1:
        raise ValueError('报告格式不明：请在开头填写唯一 task_id: 任务ID，可附 self_reported_status: 状态。')
    if statuses and not statuses[0]:
        raise ValueError('报告 self_reported_status 不能为空；不确定时填写 unknown。')
    return _identifier(ids[0]), statuses[0] if statuses else 'unknown'


def import_task_result(package_path, task_id, report_path) -> dict:
    """Read a selected UTF-8 report; append evidence atomically, without executing it."""
    package = load_package(package_path)
    if task_id not in {task['id'] for task in package['tasks']}:
        raise ValueError('任务 ID 不在此任务包中。')
    try:
        raw = _report_bytes(report_path)
        text = raw.decode('utf-8-sig')
    except (OSError, UnicodeError):
        raise ValueError('结果报告不存在、不可读或不是 UTF-8 文本。') from None
    if not text.strip():
        raise ValueError('结果报告为空白。')
    report_id, status = _report_metadata(text)
    if report_id != task_id:
        raise ValueError('报告 task_id 与所选任务不一致。')
    safe = _safe_text(text)
    status = _safe_text(status)
    root = _package_root(package_path)
    result_dir = root / 'results'
    result_id = uuid.uuid4().hex
    redacted = safe != text
    stored = safe.encode('utf-8') if redacted else raw
    record = dict(task_id=task_id, imported_at=_now(), self_reported_status=status,
                  verification_status='unverified', original_sha256=hashlib.sha256(raw).hexdigest(),
                  stored_sha256=hashlib.sha256(stored).hexdigest(), redacted=redacted,
                  evidence_path=f'results/{result_id}/report.md', limitations=LIMITATIONS.copy())
    with tempfile.TemporaryDirectory(prefix='.import-', dir=result_dir) as temporary:
        staging = Path(temporary) / 'evidence'
        staging.mkdir()
        (staging / 'report.md').write_bytes(stored)
        (staging / 'record.json').write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding='utf-8')
        _publish_directory(staging, result_dir / result_id)
    return record
