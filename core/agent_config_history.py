"""Credential-free settings revisions, committed with the settings file itself."""
from copy import deepcopy
from dataclasses import asdict
from datetime import datetime, timezone
import json
from pathlib import Path
import re

HISTORY_KEY = '_config_history'
AGENT_FIELDS = {'id', 'kind', 'enabled', 'timeout_seconds', 'max_output_tokens', 'max_output_chars', 'protocol'}
HIDDEN_FIELDS = {'name', 'model', 'args', 'env', 'base_url', 'api_key_env', 'executable'}


def snapshot(raw):
    from .settings import AppSettings
    result = asdict(AppSettings())
    allowed = set(result) - {'agents'}
    result.update({key: deepcopy(value) for key, value in raw.items() if key in allowed})
    for key in ('schema_version', 'stage_timeout_seconds', 'total_timeout_seconds'):
        if isinstance(result[key], str) or (type(result[key]) is float and result[key].is_integer()):
            result[key] = int(result[key])
    if isinstance(result['output_multiplier'], str):
        result['output_multiplier'] = float(result['output_multiplier'])
    result['agents'] = [{key: deepcopy(value) for key, value in agent.items() if key in AGENT_FIELDS}
                        for agent in raw.get('agents', [])]
    return result


def updated_history(existing, updated, source):
    if source not in {'settings', 'history_restore'}:
        raise ValueError('无效的配置修改来源')
    history = existing.get(HISTORY_KEY, [])
    validate_history(history)
    before, after = snapshot(existing), snapshot(updated)
    changed = [key for key in after if before.get(key) != after[key]]
    old_agents = {a['id']: a for a in existing.get('agents', [])}
    hidden = sorted({key for agent in updated.get('agents', []) for key in HIDDEN_FIELDS
                     if agent.get(key) != old_agents.get(agent['id'], {}).get(key)})
    if not changed and not hidden:
        return history
    record = {'schema_version': 1, 'source': source,
              'time': datetime.now(timezone.utc).isoformat(), 'before': before, 'after': after,
              'changed_fields': changed, 'hidden_changed_fields': hidden}
    result = (history + [record])[-100:]
    validate_history(result)
    if len(json.dumps(result).encode('utf-8')) > 4 * 1024 * 1024:
        raise ValueError('配置历史过大，请人工归档')
    return result


def validate_history(history):
    try:
        _validate_history(history)
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError, OverflowError):
        raise ValueError('配置历史损坏，拒绝保存或恢复') from None


def _validate_history(history):
    if not isinstance(history, list) or len(history) > 100:
        raise ValueError('配置历史结构损坏')
    for row in history:
        if (not isinstance(row, dict) or set(row) != {'schema_version', 'source', 'time', 'before', 'after', 'changed_fields', 'hidden_changed_fields'}
                or type(row['schema_version']) is not int or row['schema_version'] != 1 or row['source'] not in {'settings', 'history_restore'}
                or not isinstance(row['time'], str)):
            raise ValueError('配置历史记录损坏')
        datetime.fromisoformat(row['time'])
        for side in ('before', 'after'):
            raw = row[side]
            if not isinstance(raw, dict) or snapshot(raw) != raw:
                raise ValueError('配置历史包含非允许字段')
            for agent in raw.get('agents', []):
                if not isinstance(agent, dict) or not re.fullmatch('[0-9a-f]{32}', agent.get('id', '')):
                    raise ValueError('配置历史 Agent 损坏')
            from .settings import AppSettings, validate_settings
            candidate = deepcopy(raw)
            candidate['agents'] = [{**agent, 'name': '历史成员'} for agent in raw['agents']]
            validate_settings(AppSettings(**candidate))
        if (not isinstance(row['changed_fields'], list) or not isinstance(row['hidden_changed_fields'], list)
                or row['changed_fields'] != [key for key in row['after'] if row['before'].get(key) != row['after'][key]]
                or any(key not in HIDDEN_FIELDS for key in row['hidden_changed_fields'])):
            raise ValueError('配置历史差异损坏')


def load_history(path=None):
    from .settings import settings_path
    path = Path(path or settings_path())
    if not path.exists():
        return []
    if path.is_symlink() or path.stat().st_size > 8 * 1024 * 1024:
        raise ValueError('配置历史文件过大')
    try:
        raw = json.loads(path.read_text(encoding='utf-8'))
    except (ValueError, RecursionError, UnicodeError):
        raise ValueError('配置历史文件无法读取') from None
    if not isinstance(raw, dict):
        raise ValueError('配置历史文件必须为对象')
    history = raw.get(HISTORY_KEY, [])
    validate_history(history)
    return history


def restore_version(index, *, expected_revision, path=None, side='after'):
    from .settings import load_settings, save_settings, validate_settings, SettingsConflictError
    if side not in ('before', 'after'):
        raise ValueError('无效的恢复侧')
    settings, revision = load_settings(path)
    if revision != expected_revision:
        raise SettingsConflictError('设置已修改，请刷新历史')
    history = load_history(path)
    if type(index) is not int or not 0 <= index < len(history):
        raise ValueError('配置版本不存在')
    historical = history[index][side]
    before = {a['id']: a for a in history[index]['before']['agents']}
    after = {a['id']: a for a in history[index]['after']['agents']}
    affected = {key for key in before.keys() | after.keys() if before.get(key) != after.get(key)}
    current = {a['id']: a for a in settings.agents}
    for old in historical.get('agents', []):
        if old['id'] not in affected:
            continue
        if old['id'] not in current:
            continue  # Deleted agents require explicit re-creation and credential entry.
        target = current[old['id']]
        if target['kind'] != old['kind']:
            continue
        for key in AGENT_FIELDS - {'id', 'kind', 'enabled'}:
            target.pop(key, None)
        for key, value in old.items():
            if key not in {'id', 'kind', 'enabled'}:
                target[key] = deepcopy(value)
        target['enabled'] = False
    # A restored disabled member must not remain assigned to a native role.
    disabled = {a['id'] for a in settings.agents if not a['enabled']}
    for role in ('architect_provider', 'critic_provider', 'reviewer_provider', 'synthesizer_provider'):
        if getattr(settings, role) in disabled or (getattr(settings, role) not in {'codex', 'dsh', 'claude'} and getattr(settings, role) not in current):
            setattr(settings, role, 'codex')
    validate_settings(settings)
    revision = save_settings(settings, expected_revision=revision, path=path, source='history_restore')
    return settings, revision
