"""Immutable text feedback copies, isolated from original evidence and code delivery."""
from __future__ import annotations

import re
import os
import json
import uuid

from .decision_inbox import (checked_path, clean_text, digest, file_lock, load_store,
                             now, read_bytes, run_root, save_store, source_record, validate_source)
from .execution_state import _atomic_write_text

ARTIFACTS = ('01-codex-initial.md', '02-dsh-critique.md', '03-claude-review.md',
             '03-codex-final.md', '04-codex-final.md', '09-execution-final.md', '09-modification-final.md')


def _identity(sha256, source, parent):
    return digest(json.dumps([sha256, source, parent], sort_keys=True).encode('utf-8'))


def _store(root):
    store = load_store(root, 'artifact-feedback/index.json', 'versions')
    comments = store.setdefault('comments', [])
    if not isinstance(comments, list) or len(comments) > 1000:
        raise ValueError('评论记录结构无效')
    seen = set()
    for version in store['versions']:
        if (not isinstance(version.get('id'), str) or not re.fullmatch('[0-9a-f]{64}', version['id'])
                or version['id'] in seen or not isinstance(version.get('source'), dict)
                or not all(isinstance(version.get(k), str) for k in ('created_at', 'basis'))):
            raise ValueError('版本记录损坏')
        validate_source(root, version['source'])
        if (not isinstance(version.get('sha256'), str) or not re.fullmatch('[0-9a-f]{64}', version['sha256'])
                or _identity(version['sha256'], version['source'], version.get('parent')) != version['id']):
            raise ValueError('版本哈希或身份损坏')
        if version['source']['path'] not in ARTIFACTS or (version.get('parent') is not None and
                (not isinstance(version['parent'], str) or version['parent'] not in seen)):
            raise ValueError('版本来源或父版本无效')
        seen.add(version['id'])
    comment_ids = set()
    for comment in comments:
        if (not isinstance(comment, dict) or not isinstance(comment.get('id'), str)
                or comment['id'] in comment_ids or comment.get('version') not in seen
                or comment.get('status') not in {'open', 'resolved'}
                or not all(isinstance(comment.get(k), str) for k in ('anchor', 'text', 'created_at'))):
            raise ValueError('评论记录损坏')
        comment_ids.add(comment['id'])
    return store


def _validate_anchor(content, anchor):
    paragraphs = re.split(r'\r?\n\s*\r?\n', content.strip())
    if anchor != 'whole' and (not isinstance(anchor, str) or not re.fullmatch('[1-9][0-9]{0,5}', anchor)
                              or int(anchor) > len(paragraphs)):
        raise ValueError('锚点须为 whole 或当前版本的段落序号（从 1 开始）')


def _prepare(directory):
    root = run_root(directory)
    checked_path(root, 'artifact-feedback').mkdir(exist_ok=True)
    return root


def _version(root, store, identifier):
    version = next((v for v in store['versions'] if v['id'] == identifier), None)
    if version is None:
        raise ValueError('版本不存在')
    raw = read_bytes(root, 'artifact-feedback/' + identifier + '.txt')
    if digest(raw) != version['sha256']:
        raise ValueError('版本内容或哈希已改变，拒绝过期锚点')
    return version, clean_text(raw.decode('utf-8'), 500000)


def _append(root, store, text, source, parent, basis):
    text = clean_text(text, 500000).replace('\r\n', '\n')
    # The existing atomic text writer uses native line endings on Windows.
    encoded = text.replace('\n', os.linesep).encode('utf-8')
    sha256 = digest(encoded)
    identifier = _identity(sha256, source, parent)
    existing = next((v for v in store['versions'] if v['id'] == identifier), None)
    if existing:
        _version(root, store, identifier)
        return existing
    if len(store['versions']) >= 1000:
        raise ValueError('版本数量达到上限')
    version = dict(id=identifier, sha256=sha256, source=source, parent=parent, created_at=now(), basis=clean_text(basis))
    path = checked_path(root, 'artifact-feedback/' + identifier + '.txt')
    if path.exists():
        if read_bytes(root, 'artifact-feedback/' + identifier + '.txt') != encoded:
            raise ValueError('版本路径已有不同内容')
    else:
        _atomic_write_text(path, text)
    store['versions'].append(version)
    save_store(root, 'artifact-feedback/index.json', store)
    return version


def capture_artifact(directory, name):
    if name not in ARTIFACTS:
        raise ValueError('只允许已有文字产物；代码、批准和冻结补丁不能编辑')
    root = _prepare(directory)
    with file_lock(checked_path(root, 'artifact-feedback/feedback.lock')):
        store = _store(root)
        # Reuse the safe evidence projection: final JSON service errors are never copied raw.
        from .run_inspection import inspect_run
        artifact = next((a for a in inspect_run(root)['artifacts'] if a['path'] == name), None)
        if artifact is None:
            raise ValueError('产物不存在或无法安全读取')
        return _append(root, store, artifact['text'], source_record(root, name), None, '原运行文字产物副本')


def list_versions(directory):
    root = run_root(directory)
    return _store(root)['versions']


def version_text(directory, identifier):
    root = run_root(directory)
    return _version(root, _store(root), identifier)[1]


def revise_artifact(directory, identifier, text, basis):
    root = _prepare(directory)
    with file_lock(checked_path(root, 'artifact-feedback/feedback.lock')):
        store = _store(root)
        parent, _ = _version(root, store, identifier)
        return _append(root, store, text, parent['source'], identifier, basis)


def add_comment(directory, identifier, anchor, text):
    root = _prepare(directory)
    with file_lock(checked_path(root, 'artifact-feedback/feedback.lock')):
        store = _store(root)
        _, content = _version(root, store, identifier)
        _validate_anchor(content, anchor)
        if len(store['comments']) >= 1000:
            raise ValueError('评论数量达到上限')
        comment = dict(id=uuid.uuid4().hex, version=identifier, anchor=anchor, text=clean_text(text),
                       status='open', created_at=now(), resolution=None)
        store['comments'].append(comment)
        save_store(root, 'artifact-feedback/index.json', store)
        return comment


def comments_for(directory, identifier):
    root = run_root(directory)
    store = _store(root)
    _, content = _version(root, store, identifier)
    comments = [c for c in store['comments'] if c['version'] == identifier]
    for comment in comments:
        _validate_anchor(content, comment['anchor'])
    return comments


def resolve_comment(directory, identifier, basis):
    root = _prepare(directory)
    with file_lock(checked_path(root, 'artifact-feedback/feedback.lock')):
        store = _store(root)
        comment = next((c for c in store['comments'] if c['id'] == identifier), None)
        if comment is None or comment['status'] != 'open':
            raise ValueError('评论不存在或已处理')
        _, content = _version(root, store, comment['version'])
        _validate_anchor(content, comment['anchor'])
        comment.update(status='resolved', resolution=dict(basis=clean_text(basis), at=now(), actor='人工'))
        save_store(root, 'artifact-feedback/index.json', store)


def feedback_task(directory, identifier, *, confirmed=False):
    if confirmed is not True:
        raise ValueError('需要人工确认；反馈不会自动发起调用')
    root = run_root(directory)
    store = _store(root)
    comment = next((c for c in store['comments'] if c['id'] == identifier), None)
    if comment is None:
        raise ValueError('评论不存在')
    version, content = _version(root, store, comment['version'])
    _validate_anchor(content, comment['anchor'])
    return dict(schema_version=1, source_run=str(root), version=comment['version'], sha256=version['sha256'], comment_id=identifier,
                instructions='请重新规划以下反馈任务；代码改动仍需正常审批。\n'
                             + '版本：' + comment['version'] + '\n锚点：' + comment['anchor'] + '\n' + comment['text'])
