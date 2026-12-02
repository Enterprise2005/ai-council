"""Read-only projections of existing evidence; never execution or approval authority."""
from __future__ import annotations

import hashlib
import json
import math
import re
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from .adapters import _redact_sensitive
from .custom_agents import agent_snapshot


LIMITATIONS = [
    '静态记录可能缺失、被修改或尚未写完；本报告不授予批准或执行权限。',
    '重试必须经原文本入口复验会话、目标、成员、配置与计划绑定并再次确认费用。',
    '模型验收与机器测试分列；模型累计耗时含并行，不是墙钟耗时。',
    '未知用量和费用不按零计；CLI 内部请求次数不可见。',
    '脱敏不读取凭据，不能保证识别任意未知或编码机密；原始错误正文不展示。',
]
TASK_STATES = {'pending', 'running', 'completed', 'failed', 'blocked', 'cancelled', 'timed_out', 'budget_exceeded'}
RETRY_STATES = {'failed', 'partial', 'paused', 'cancelled', 'timed_out', 'acceptance_failed', 'budget_exceeded', 'budget_stopped'}
ERROR_CATEGORIES = {
    'cancelled': 'cancelled', 'timed_out': 'total_timeout', 'budget_exceeded': 'budget_stop',
    'budget_stopped': 'budget_stop', 'acceptance_failed': 'acceptance_failed',
    'failed': 'call_failed', 'planning_failed': 'call_failed', 'blocked': 'dependency_blocked',
    'paused': 'member_paused',
}
DIAGNOSTICS = {'authentication', 'model', 'rate_limit', 'server', 'network', 'timeout',
               'incomplete', 'protocol', 'not_found', 'request'}
MAX_BYTES = 2 * 1024 * 1024


def _safe(value, depth=0):
    """Drop credential/command/error fields, including in malicious old snapshots."""
    if depth >= 32:
        return '[嵌套过深，已隐藏]'
    if isinstance(value, dict):
        return {_redact_sensitive(str(key)): _safe(item, depth + 1) for key, item in value.items()
                if not re.search(r'(?i)api.?key|secret|password|(?<!total_)\btoken\b|access.?token|auth.?token|authorization|credential|\benv\b|^args$|^argv$|command|stderr|stdout|^error$|exception', str(key))}
    if isinstance(value, list):
        return [_safe(item, depth + 1) for item in value]
    if isinstance(value, str):
        value = _redact_sensitive(value)
        value = re.sub(r'(?i)(\b(?:password|secret|access_token|auth_token)\s*[:=]\s*)\S+', r'\1[REDACTED]', value)
        value = re.sub(r'(?i)(--(?:api[-_]?key|password|token|secret|auth[-_]?token)(?:\s+|=))\S+', r'\1[REDACTED]', value)
        # URL credentials and query strings are not needed to compare service identity.
        def url(match):
            try:
                parsed = urlsplit(match.group())
                host = parsed.hostname or ''
                if ':' in host:
                    host = '[' + host + ']'
                return urlunsplit((parsed.scheme, host + (':' + str(parsed.port) if parsed.port else ''), parsed.path, '', ''))
            except ValueError:
                return '[URL 已隐藏]'
        return re.sub(r'https?://[^\s\"<>]+', url, value)
    return None if isinstance(value, float) and not math.isfinite(value) else value


def _number(value):
    try:
        return value if type(value) in (int, float) and value >= 0 and math.isfinite(value) else None
    except OverflowError:
        return None


def _status(value):
    return value if isinstance(value, str) and re.fullmatch('[a-z_]{1,48}', value) else 'unknown'


def _text(value):
    return value if isinstance(value, str) else None


def inspect_run(run_directory, *, current_binding=None) -> dict:
    """Inspect disk only. Optional current_binding is the existing retry binding digest.

    eligible means a static candidate for existing_text_retry, not a passed execution
    gate. No binding supplied means current configuration is UNKNOWN, not unchanged.
    Unknown explicit schema versions raise ValueError; corrupt/missing data is shown.
    """
    root = Path(run_directory).resolve()
    failures, unknown = [], []

    def failure(category, stage, member=None, diagnostic=None):
        failures.append(dict(category=category, stage=stage, member_id=member,
                             diagnostic=diagnostic if isinstance(diagnostic, str) and diagnostic in DIAGNOSTICS else None))

    def read(name, required=False):
        path = root / name
        try:
            if not path.resolve().is_relative_to(root) or path.is_symlink():
                raise ValueError('outside evidence directory')
            if path.stat().st_size > MAX_BYTES:
                raise ValueError('oversized evidence')
            value = json.loads(path.read_text(encoding='utf-8'))
            if not isinstance(value, dict) and not (name == 'created-files.json' and isinstance(value, list)):
                raise ValueError('record must be an object')
        except FileNotFoundError:
            if required:
                unknown.append(name)
            return None
        except (OSError, ValueError, RecursionError):
            failure('record_corrupt', name)
            return None
        if isinstance(value, dict) and 'schema_version' in value and (type(value['schema_version']) is not int or value['schema_version'] != 1):
            raise ValueError('不支持的记录 schema_version：' + name)
        known_mcp = (value.get('source') == 'mcp' and value.get('tool') in ('start_dsh', 'consult_dsh')) if isinstance(value, dict) else False
        if name == 'manifest.json' and 'version' in value and (type(value['version']) is not int or
                (value['version'] not in range(1, 7) and not (value['version'] == 7 and known_mcp))):
            raise ValueError('不支持的 manifest version')
        if name == 'execution-checkpoint.json' and 'version' in value and (type(value['version']) is not int or value['version'] != 1):
            raise ValueError('不支持的 checkpoint version')
        return value

    manifest = read('manifest.json', True) or {}
    plan = read('automatic-plan.json')
    result = read('automatic-result.json')
    context = read('execution-context.json')
    checkpoint = read('execution-checkpoint.json')
    machine = read('machine-verification.json')
    parallel = read('parallel-tasks.json')
    file_artifacts = read('created-files.json')
    status = _status(manifest.get('status'))
    if status in ERROR_CATEGORIES:
        failure(ERROR_CATEGORIES[status], 'run')
    if result and _status(result.get('status')) != status:
        failure('record_inconsistent', 'automatic-result.json')
    if plan is not None and (not isinstance(plan.get('tasks'), list) or any(not isinstance(t, dict) for t in plan['tasks'])):
        failure('record_corrupt', 'automatic-plan.json')
        plan = None
    tasks = result.get('tasks') if result else None
    if tasks is not None and (not isinstance(tasks, dict) or any(not isinstance(t, dict) for t in tasks.values())):
        failure('record_corrupt', 'automatic-result.json:tasks')
        tasks = None
    task_projection = {}
    for identifier, task in (tasks or {}).items():
        state = _status(task.get('status'))
        text = _text(task.get('text'))
        task_projection[identifier] = dict(status=state, member_id=_text(task.get('member_id')), text=text,
            sha256=hashlib.sha256(text.encode('utf-8')).hexdigest() if text is not None else None)
        if state in ERROR_CATEGORIES:
            failure(ERROR_CATEGORIES[state], identifier, task.get('member_id'), task.get('diagnostic_code'))
        if task.get('persistenceError'):
            failure('persistence_failed', identifier, task.get('member_id'))

    stages = {}
    file_tasks = parallel.get('tasks') if parallel else None
    if file_tasks is not None and (not isinstance(file_tasks, dict) or any(not isinstance(t, dict) for t in file_tasks.values())):
        failure('record_corrupt', 'parallel-tasks.json')
        file_tasks = None
    for name, stage in (file_tasks or {}).items():
        stages['parallel-tasks:' + name] = stage
    for section in ('stages', 'executionStages', 'modificationStages'):
        values = manifest.get(section)
        if values is None:
            continue
        if not isinstance(values, dict):
            failure('record_corrupt', section)
            continue
        for name, stage in values.items():
            if not isinstance(stage, dict):
                failure('record_corrupt', section + ':' + name)
                continue
            stages[section + ':' + name] = stage
    call_dir = root / 'model-calls'
    try:
        paths = sorted(call_dir.glob('*.json')) if call_dir.resolve().is_relative_to(root) else []
    except OSError:
        paths = []
        failure('record_corrupt', 'model-calls')
    for path in paths:
        stage = read('model-calls/' + path.name)
        if stage is not None:
            stages['model-calls/' + path.name] = stage
    old_calls = result.get('calls') if result else None
    if isinstance(old_calls, list):
        for index, call in enumerate(old_calls):
            if not isinstance(call, dict):
                failure('record_corrupt', 'automatic-result.json:calls')
                continue
            stages['automatic-call:' + str(index)] = dict(callId=call.get('call_id'),
                provider=call.get('member_id'), exitCode=None, status=call.get('status'),
                durationSeconds=call.get('duration_seconds'), usage=call.get('usage'), model=call.get('model'))
    elif old_calls is not None:
        failure('record_corrupt', 'automatic-result.json:calls')

    calls, seen = [], set()
    for name, stage in sorted(stages.items(), key=lambda pair: (not pair[0].startswith('model-calls/'), pair[0])):
        member = _text(stage.get('provider'))
        if stage.get('persistenceError'):
            failure('persistence_failed', name, member)
        state = _status(stage.get('status'))
        if state in ERROR_CATEGORIES or stage.get('exitCode') not in (None, 0):
            failure(ERROR_CATEGORIES.get(state, 'call_failed'), name, member, stage.get('diagnostic_code'))
        if 'exitCode' not in stage or stage.get('aggregate') or stage.get('provider') == 'Codex workers':
            continue
        identity = stage.get('callId')
        if not isinstance(identity, str):
            identity = name
        if identity in seen:
            continue
        seen.add(identity)
        snapshot = stage.get('agentSnapshot')
        calls.append(dict(call_id=identity, stage=name, member_id=member,
            requested_model=stage.get('requestedModel'), reported_model=stage.get('model'),
            snapshot=agent_snapshot(snapshot) if isinstance(snapshot, dict) else None,
            duration_seconds=_number(stage.get('durationSeconds')), usage=stage.get('usage')))

    durations, tokens = [], []
    for call in calls:
        durations.append(call['duration_seconds'])
        usage = call['usage'] if isinstance(call['usage'], dict) else {}
        count = usage.get('totalTokens', usage.get('total_tokens'))
        if count is None:
            incoming, outgoing = usage.get('input_tokens'), usage.get('output_tokens')
            count = incoming + outgoing if type(incoming) is int and type(outgoing) is int and min(incoming, outgoing) >= 0 else None
        tokens.append(count if type(count) is int and count >= 0 else None)
    def total(values):
        return sum(values) if values and all(v is not None for v in values) else None

    artifacts = []
    for name in ('01-codex-initial.md', '02-dsh-critique.md', '03-claude-review.md', '03-codex-final.md', '04-codex-final.md',
                 '09-execution-final.md', '09-modification-final.md'):
        path = root / name
        try:
            if not path.exists():
                continue
            if path.is_symlink() or not path.resolve().is_relative_to(root) or path.stat().st_size > MAX_BYTES:
                raise ValueError('unsafe artifact')
            raw = path.read_bytes()
            text = raw.decode('utf-8')
            # Final automatic JSON embeds service errors; expose its safe projection instead.
            if name == '09-execution-final.md' and result is not None:
                text = json.dumps(dict(tasks=task_projection, text=result.get('text')), ensure_ascii=False)
            artifacts.append(dict(path=name, sha256=hashlib.sha256(raw).hexdigest(), text=_safe(text)))
        except (OSError, ValueError):
            failure('record_corrupt', name)

    attempts = []
    for path in sorted(root.glob('automatic-attempt-*.json')):
        attempt_record = read(path.name)
        if attempt_record is not None:
            attempts.append(dict(path=path.name, attempt=attempt_record.get('attempt'), status=_status(attempt_record.get('status'))))

    recovery = dict(eligible=False, reason='没有完整的可重试文本记录', method='none',
        runtime_binding_required=True, binding_check='unknown' if current_binding is None else 'mismatch',
        preserved_tasks=[], rerun_tasks=[], reintegrate=True, reaccept=True,
        may_charge=True, estimated_calls=None, estimate_only=True)
    if plan and result and tasks:
        recovery['preserved_tasks'] = [key for key, item in tasks.items() if item.get('status') == 'completed']
        recovery['rerun_tasks'] = [key for key, item in tasks.items() if item.get('status') != 'completed']
        binding = result.get('binding')
        binding_valid = isinstance(binding, str) and bool(re.fullmatch('[0-9a-f]{64}', binding))
        if current_binding is not None:
            recovery['binding_check'] = 'match' if binding_valid and current_binding == binding else 'mismatch'
        ids = [t.get('id') for t in plan['tasks']]
        known_tasks = (all(isinstance(x, str) for x in ids) and len(set(ids)) == len(ids)
                       and set(ids) == set(tasks) and all(_status(t.get('status')) in TASK_STATES for t in tasks.values())
                       and all(isinstance(t.get('text'), str) and t['text'].strip()
                               for t in tasks.values() if t.get('status') == 'completed'))
        attempt = result.get('attempt')
        if plan.get('task_type') != 'text' or context or checkpoint:
            recovery['reason'] = '文件恢复保留原审批、配置与检查点入口，本报告不开放续跑'
        elif status not in RETRY_STATES:
            recovery['reason'] = '当前状态未知、仍在运行或无需失败重试'
        elif not known_tasks or not binding_valid or type(attempt) is not int:
            recovery['reason'] = '任务状态、尝试次数或原绑定未知'
        elif attempt < 1 or attempt >= 3:
            recovery['reason'] = '已达三次受控尝试上限或尝试次数无效'
        elif current_binding is not None and recovery['binding_check'] != 'match':
            recovery['reason'] = '当前配置或计划绑定已改变，必须新建运行'
        elif any(f['category'] in {'record_corrupt', 'record_inconsistent', 'persistence_failed'} for f in failures):
            recovery['reason'] = '记录损坏、不一致或写盘失败，不能据此恢复'
        else:
            recovery.update(eligible=True, method='existing_text_retry',
                reason='仅静态候选；必须由现有文本重试入口复验绑定并再次确认可能收费',
                estimated_calls=len(recovery['rerun_tasks']) + 2)

    acceptance = result.get('acceptance') if result else None
    members = sorted({c['member_id'] for c in calls if c['member_id'] is not None}
                     | {t['member_id'] for t in task_projection.values() if t.get('member_id') is not None}
                     | {t['member_id'] for t in (plan or {}).get('tasks', []) if isinstance(t.get('member_id'), str)}
                     | {plan[role] for role in ('planner', 'integrator', 'verifier') if plan and isinstance(plan.get(role), str)})
    snapshots = (result or {}).get('member_snapshots', (plan or {}).get('member_snapshots'))
    snapshots = {key: agent_snapshot(value) for key, value in snapshots.items() if isinstance(value, dict)} if isinstance(snapshots, dict) else None
    report = dict(schema_version=1, status=status, failures=failures, artifacts=artifacts,
        recovery=recovery, limitations=list(LIMITATIONS), unknown=unknown,
        goal=manifest.get('goal', plan.get('goal') if plan else None),
        plan=plan, tasks=task_projection if tasks is not None else None, file_tasks=file_tasks, file_artifacts=file_artifacts,
        calls=calls, attempts=attempts, member_ids=members or None, member_snapshots=snapshots,
        metrics=dict(tokens=total(tokens), model_duration_seconds=total(durations),
            wall_duration_seconds=_number(manifest.get('wallDurationSeconds'))),
        evidence=dict(model_acceptance=acceptance, machine=machine),
        execution=dict(context=context, checkpoint=checkpoint),
        budget=result.get('budget', manifest.get('budget')) if result else manifest.get('budget'))
    if result and isinstance(result.get('limitations'), list):
        report['limitations'].extend(x for x in result['limitations'] if isinstance(x, str))
    return _safe(report)


def compare_runs(left, right) -> dict:
    """Compare two directories. Missing data remains unknown, including on both sides."""
    a, b = inspect_run(left), inspect_run(right)
    differences, unknown = [], []

    def compare(field, x, y):
        if x is None or y is None or x == 'unknown' or y == 'unknown':
            unknown.append(field)
        elif isinstance(x, dict) and isinstance(y, dict):
            for key in sorted(set(x) | set(y)):
                compare(field + '.' + key, x.get(key), y.get(key))
        elif x != y:
            differences.append(dict(field=field, left=x, right=y))

    for field in ('status', 'goal', 'member_ids', 'member_snapshots', 'plan', 'tasks', 'file_tasks', 'file_artifacts', 'calls',
                  'artifacts', 'metrics', 'evidence', 'budget', 'execution'):
        compare(field, a[field], b[field])
    return dict(schema_version=1, differences=differences, unknown=unknown,
                limitations=list(LIMITATIONS))
