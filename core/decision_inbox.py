"""Run-local human decisions. Records never confer execution authority."""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path

from .execution import _write_json
from .execution_state import file_lock
from .handoff_packages import _safe_text

MAX_BYTES = 2 * 1024 * 1024
KINDS = {'approval', 'needs_information', 'failure', 'conflict'}
APPROVAL_STATES = {'awaiting_approval', 'pending_approval', 'proposal_ready'}
FAILED_STATES = {'failed', 'partial', 'paused', 'planning_failed', 'acceptance_failed', 'blocked',
                 'cancelled', 'interrupted', 'timed_out', 'budget_exceeded', 'budget_stopped'}


def now():
    return datetime.now(timezone.utc).isoformat()


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def checked_path(root, name):
    root = Path(root).resolve(strict=True)
    path = root / name
    if (not isinstance(name, str) or not name or Path(name).is_absolute()
            or Path(name).drive or '..' in Path(name).parts):
        raise ValueError('必须使用运行内相对路径')
    if not path.resolve().is_relative_to(root):
        raise ValueError('路径越出运行目录')
    for component in (path, *path.parents):
        if component == root:
            break
        if component.is_symlink() or component.is_junction():
            raise ValueError('不接受链接或目录联接')
    return path


def read_bytes(root, name):
    path = checked_path(root, name)
    with path.open('rb') as stream:
        raw = stream.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise ValueError('记录超过 2 MiB 上限')
    return raw


def read_record(root, name):
    value = json.loads(read_bytes(root, name))
    if not isinstance(value, dict):
        raise ValueError('记录必须是对象')
    return value


def run_root(directory):
    root = Path(directory).resolve(strict=True)
    read_record(root, 'manifest.json')
    return root


def load_store(root, name, field):
    try:
        value = read_record(root, name)
    except FileNotFoundError:
        return dict(schema_version=1, **{field: []})
    if (type(value.get('schema_version')) is not int or value['schema_version'] != 1
            or not isinstance(value.get(field), list) or len(value[field]) > 1000
            or any(not isinstance(item, dict) for item in value[field])):
        raise ValueError('记录版本或结构无效')
    text = json.dumps(value, ensure_ascii=False)
    if _safe_text(text) != text:
        raise ValueError('记录包含敏感内容')
    return value


def save_store(root, name, value):
    text = json.dumps(value, ensure_ascii=False, allow_nan=False)
    if len(text.encode('utf-8')) > MAX_BYTES:
        raise ValueError('记录超过 2 MiB 上限')
    if _safe_text(text) != text:
        raise ValueError('记录包含敏感内容')
    _write_json(checked_path(root, name), value)


def clean_text(text, limit=12000):
    if not isinstance(text, str) or not text.strip() or len(text) > limit:
        raise ValueError('文本不能为空或超过长度上限')
    safe = _safe_text(text.strip())
    if safe != text.strip():
        raise ValueError('请移除敏感凭据后再保存')
    return safe


def source_record(root, name):
    return dict(path=name, sha256=digest(read_bytes(root, name)))


def validate_source(root, source):
    if (not isinstance(source, dict) or not isinstance(source.get('path'), str)
            or not isinstance(source.get('sha256'), str) or not re.fullmatch('[0-9a-f]{64}', source['sha256'])):
        raise ValueError('来源记录损坏')
    checked_path(root, source['path'])


def _validate_items(root, items):
    ids = set()
    for item in items:
        if (not isinstance(item.get('id'), str) or item['id'] in ids
                or item.get('kind') not in KINDS or item.get('status') not in {'open', 'resolved'}
                or not isinstance(item.get('source'), dict)
                or not all(isinstance(item.get(key), str) for key in ('task_id', 'reason', 'proposer', 'created_at'))):
            raise ValueError('待办记录损坏')
        ids.add(item['id'])
        validate_source(root, item['source'])


def _add(items, kind, task_id, reason, proposer, source, *, manual=False):
    if kind not in KINDS:
        raise ValueError('未知待办种类')
    task_id = clean_text(task_id or 'run', 128)
    reason, proposer = clean_text(reason), clean_text(proposer, 256)
    identity = digest(json.dumps([kind, task_id, source, *([reason, proposer] if manual else [])], sort_keys=True).encode())
    existing = next((i for i in items if i['id'] == identity), None)
    if existing:
        return existing
    if len(items) >= 1000:
        raise ValueError('待办数量达到上限')
    item = dict(id=identity, kind=kind, task_id=task_id, reason=clean_text(reason),
                proposer=clean_text(proposer, 256), source=source, created_at=now(), status='open', resolution=None)
    items.append(item)
    return item


def sync_inbox(directory):
    root = run_root(directory)
    with file_lock(checked_path(root, 'decision-inbox.lock')):
        store = load_store(root, 'decision-inbox.json', 'items')
        items = store['items']
        _validate_items(root, items)
        for name in ('manifest.json', 'automatic-result.json', 'parallel-tasks.json'):
            try:
                record = read_record(root, name)
            except FileNotFoundError:
                continue
            source = source_record(root, name)
            status = record.get('status')
            if status in APPROVAL_STATES:
                _add(items, 'approval', '', '方案待审阅；必须走原绑定审批流程', '运行记录', source)
            elif status in FAILED_STATES:
                _add(items, 'failure', '', '运行状态：' + status + '；请检查原运行证据', '运行记录', source)
            elif status in {'needs_information', 'conflict'}:
                _add(items, status, '', '等待补资料或冲突决策；改变需求需重新规划', '运行记录', source)
            tasks = record.get('tasks', {})
            if isinstance(tasks, dict):
                for identifier, task in tasks.items():
                    if isinstance(task, dict) and task.get('status') in FAILED_STATES:
                        _add(items, 'failure', identifier, '子任务状态：' + task['status'], '运行记录', source)
        save_store(root, 'decision-inbox.json', store)
        return items


def add_item(directory, kind, task_id, reason, proposer, source_path):
    root = run_root(directory)
    if kind not in {'needs_information', 'conflict'}:
        raise ValueError('人工仅登记补资料或冲突；批准和失败必须来自运行状态')
    with file_lock(checked_path(root, 'decision-inbox.lock')):
        store = load_store(root, 'decision-inbox.json', 'items')
        _validate_items(root, store['items'])
        item = _add(store['items'], kind, task_id, reason, proposer, source_record(root, source_path), manual=True)
        save_store(root, 'decision-inbox.json', store)
        return item


def resolve_item(directory, identifier, basis):
    root = run_root(directory)
    with file_lock(checked_path(root, 'decision-inbox.lock')):
        store = load_store(root, 'decision-inbox.json', 'items')
        _validate_items(root, store['items'])
        item = next((i for i in store['items'] if i['id'] == identifier), None)
        if item is None:
            raise ValueError('待办不存在')
        if item['status'] == 'resolved':
            raise ValueError('已处理记录不能覆盖')
        item.update(status='resolved', resolution=dict(basis=clean_text(basis), at=now(), actor='人工'))
        save_store(root, 'decision-inbox.json', store)


def open_original_approval(app, directory, identifier):
    root = run_root(directory)
    item = next((i for i in sync_inbox(root) if i['id'] == identifier), None)
    if item is None or item['kind'] != 'approval' or item['status'] != 'open':
        raise ValueError('不是有效待批准事项')
    source = item['source']
    proposal = getattr(app, 'pending_proposal', None)
    if (source_record(root, source['path']) != source or not proposal
            or Path(proposal.get('run_directory', '')).resolve() != root or app._is_running()):
        raise ValueError('原上下文已改变或不在当前会话；请回原运行重新规划／审阅')
    # This only opens the existing gate; it does not resolve the inbox or grant approval.
    return app.review_and_approve()
