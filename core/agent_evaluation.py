"""主动、付费的固定小样本评估；结果仅是格式与正确性证据，不代表完整能力排名。"""
from __future__ import annotations

import ast
import hashlib
import json
import time
from datetime import datetime, timezone
from pathlib import Path

from .adapters import run_claude, run_codex, run_dsh
from .agent_credentials import resolve_key
from .custom_agents import _redact, agent_snapshot, run_custom_agent
from .execution_state import _atomic_write_text, file_lock

EVALUATION_VERSION = 1
TASKS = (
    ('analysis', '仅输出 JSON：串行流程 design=3、build=5、review=7 秒，给出 total 总秒数和 bottleneck 最慢环节名称。'),
    ('code', '仅输出 JSON，code 字段为 Python 函数 def add(a, b)，直接返回两参数之和。不要调用工具。'),
    ('testing', '仅输出 JSON，cases 数组列出去重函数应覆盖的四类输入，英文标签：empty、single、duplicates、negative。'),
    ('writing', '仅输出 JSON，title 为维护通知，body 用中文通知周六 02:00 至 03:00 维护并提醒提前保存工作，不超过80字。'),
)


WORK_SAMPLES = {
    'analysis': ('流程分析', '简单流程拆解、耗时汇总和瓶颈梳理'),
    'code': ('基础代码', '简单 Python 函数草稿（需运行测试）'),
    'testing': ('测试设计', '边界输入清单、测试用例初稿'),
    'writing': ('短文写作', '简短维护通知、按明确要求整理短文'),
}


def _valid_task_records(record):
    tasks = record.get('tasks')
    if not isinstance(tasks, list): return False
    kinds = []
    for task in tasks:
        if not isinstance(task, dict): return False
        kind = task.get('kind')
        if not isinstance(kind, str) or kind not in WORK_SAMPLES or kind in kinds: return False
        if task.get('status') not in ('completed', 'failed', 'cancelled'): return False
        score = task.get('score')
        if score is not None and (type(score) is not int or score not in (0, 1)): return False
        if task.get('status') == 'completed' and score is None: return False
        if task.get('status') != 'completed' and (score is not None or record.get('status') == 'completed'): return False
        kinds.append(kind)
    return record.get('status') != 'completed' or set(kinds) == set(WORK_SAMPLES)


def work_recommendation(record, *, concise=False):
    """Describe only the work demonstrated by current completed samples."""
    if record.get('stale'):
        return '评估已过期；当前工作适配性待重新评估。'
    if record.get('status') != 'completed':
        return '评估未完成；暂不能据此推荐工作。'
    if not _valid_task_records(record):
        return '暂无通过样本支持的工作建议；评估记录损坏或不完整，请重新评估。'
    tasks = {task.get('kind'): task for task in record.get('tasks', []) if isinstance(task, dict)}
    passed, unproven, labels = [], [], []
    for kind, (label, work) in WORK_SAMPLES.items():
        task = tasks.get(kind, {})
        if task.get('status') == 'completed' and type(task.get('score')) is int and task['score'] == 1:
            passed.append(work)
            labels.append(label)
        else:
            unproven.append(label)
    if concise:
        return ('可尝试：' + '、'.join(labels) if labels else '暂无工作建议') + '；仅固定小样本参考'
    text = '可优先尝试：' + '；'.join(passed) + '。' if passed else '暂无通过样本支持的工作建议。'
    if unproven:
        text += ' 尚未证明：' + '、'.join(unproven) + '（未通过或未测，不代表不能做）。'
    return text + ' 仅据固定小样本；复杂规划、工程实施、独立代码审查及事实核验能力未验证。'


def evaluations_path():
    return Path(__file__).resolve().parents[1] / '.runtime' / 'agent-evaluations.json'


def _configuration(settings, member):
    agents = {a['id']: a for a in settings.agents}
    if member in agents:
        config = agents[member]
        if not config.get('enabled'):
            raise ValueError('评估成员已停用')
        # 指纹包含影响调用的配置；快照不保留凭据引用和 CLI 参数。
        fingerprint = {k: v for k, v in config.items() if k not in ('name', 'enabled')}
        snapshot = agent_snapshot(config)
    elif member in ('codex', 'dsh', 'claude'):
        if member != 'codex' and not getattr(settings, 'enable_' + member):
            raise ValueError('评估成员已停用')
        fingerprint = {'provider': member, 'reasoning_effort': getattr(settings, member + '_reasoning_effort'),
                       'timeout_seconds': settings.stage_timeout_seconds}
        if member == 'codex':
            fingerprint['entry'] = settings.codex_entry
        snapshot = fingerprint
    else:
        raise ValueError('评估成员不存在')
    encoded = json.dumps(fingerprint, sort_keys=True, ensure_ascii=False).encode('utf-8')
    return snapshot, hashlib.sha256(encoded).hexdigest()


def _read(path):
    if not path.exists():
        return {}
    try:
        value = json.loads(path.read_text(encoding='utf-8'))
    except RecursionError:
        raise ValueError('能力评估缓存嵌套过深，无法安全读取') from None
    if not isinstance(value, dict):
        raise ValueError('能力评估文件必须是对象')
    return value


def load_evaluations(settings, path=None):
    records = _read(Path(path) if path is not None else evaluations_path())
    result = {}
    for member, record in records.items():
        if not isinstance(record, dict):
            continue
        try:
            _, fingerprint = _configuration(settings, member)
        except ValueError:
            fingerprint = None
        result[member] = {**record, 'stale': fingerprint is None or
            record.get('fingerprint') != fingerprint or record.get('version') != EVALUATION_VERSION
            or not _valid_task_records(record)}
    return result


def _score(kind, text):
    try:
        value = json.loads(text)
        if not isinstance(value, dict):
            return 0
        if kind == 'analysis':
            return int(type(value.get('total')) is int and value['total'] == 15 and value.get('bottleneck') == 'review')
        if kind == 'testing':
            cases = value.get('cases')
            return int(isinstance(cases, list) and all(isinstance(c, str) for c in cases)
                       and set(cases) == {'empty', 'single', 'duplicates', 'negative'})
        if kind == 'writing':
            body = value.get('body', '')
            return int(value.get('title') == '维护通知' and isinstance(body, str) and len(body) <= 80
                       and all(word in body for word in ('周六', '02:00', '03:00', '维护', '保存')))
        tree = ast.parse(value.get('code', ''))
        expected = ast.parse('def add(a, b):\n    return a + b')
        # 仅比较语法树，绝不执行模型生成代码。
        return int(ast.dump(tree) == ast.dump(expected))
    except (ValueError, TypeError, SyntaxError):
        return 0


def evaluate_agents(settings, member_ids, *, run_directory, cancel_event, emit):
    from .execution import _recorded_call
    if isinstance(member_ids, str):
        raise ValueError('请选择成员 ID 列表')
    members = list(dict.fromkeys(member_ids))
    configurations = {member: _configuration(settings, member) for member in members}
    agents = {a['id']: a for a in settings.agents}
    references = [reference for a in settings.agents
                  for reference in [a.get('api_key_env'), *a.get('env', {}).values()] if reference]
    secrets = [key for reference in references if (key := resolve_key(reference))]
    directory = Path(run_directory)
    directory.mkdir(parents=True, exist_ok=True)
    results = {}
    for member in members:
        snapshot, fingerprint = configurations[member]
        record = dict(version=EVALUATION_VERSION, fingerprint=fingerprint, snapshot=snapshot,
                      evaluated_at=datetime.now(timezone.utc).isoformat(), status='completed', tasks=[],
                      limitation='固定小样本、确定性格式检查；代码仅比较语法树，不执行，不代表完整能力排名。')
        for kind, prompt in TASKS:
            if cancel_event.is_set():
                record['status'] = 'cancelled'
                break
            started = time.monotonic()
            task = {'kind': kind, 'score': None}
            try:
                kwargs = dict(timeout_seconds=settings.stage_timeout_seconds, cancel_event=cancel_event)
                if member in agents:
                    response = _recorded_call(directory,member,run_custom_agent,agents[member], prompt, project=directory, **kwargs)
                elif member == 'codex':
                    response = _recorded_call(directory,member,run_codex,prompt, project=directory, entry=settings.codex_entry,
                        reasoning_effort=settings.codex_reasoning_effort, **kwargs)
                else:
                    runner = run_dsh if member == 'dsh' else run_claude
                    response = _recorded_call(directory,member,runner,prompt, runtime_directory=directory / member,
                        reasoning_effort=getattr(settings, member + '_reasoning_effort'), **kwargs)
                if cancel_event.is_set() or response.process.cancelled:
                    record['status'] = 'cancelled'
                    task['status'] = 'cancelled'
                elif response.process.exit_code != 0 or response.process.timed_out:
                    record['status'] = 'failed'
                    task['status'] = 'failed'
                else:
                    task.update(status='completed', score=_score(kind, response.text))
                task.update(model=response.model, model_source=response.model_source,
                            usage=response.usage, call_id=response.call_id)
            except Exception as error:
                process = getattr(error, 'result', None)
                record['status'] = 'cancelled' if cancel_event.is_set() or getattr(process,'cancelled',False) else 'failed'
                task.update(status=record['status'], error=str(error))
            task['duration_seconds'] = time.monotonic() - started
            record['tasks'].append(task)
            emit('evaluation', _redact({'member_id': member, **task}, secrets))
            if record['status'] != 'completed':
                break
        record['duration_seconds'] = sum(t['duration_seconds'] for t in record['tasks'])
        results[member] = _redact(record, secrets)
        path = evaluations_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        with file_lock(path.with_suffix(path.suffix + '.lock')):
            stored = _read(path)
            stored[member] = results[member]
            _atomic_write_text(path, json.dumps(stored, ensure_ascii=False, indent=2))
        _atomic_write_text(directory / 'agent-evaluations.json', json.dumps(results, ensure_ascii=False, indent=2))
        if record['status'] == 'cancelled':
            break
    return results
