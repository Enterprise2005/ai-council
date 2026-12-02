"""Bind automatically assigned file work to the existing approval chain."""
from __future__ import annotations

import hashlib
import json
import re


def config_fingerprint(config):
    return hashlib.sha256(json.dumps(config, sort_keys=True, ensure_ascii=False).encode('utf-8')).hexdigest()


def _data(text):
    match = re.search(r'```ai-council-plan\s*(\{.*?\})\s*```', text, re.S)
    if not match:
        raise ValueError('缺少批准方案')
    return json.loads(match.group(1))


def bind_file_plan(plan, agents):
    configured = {a['id']: a for a in agents}
    bindings = {}
    tasks = []
    for task in plan['tasks']:
        member = task['member_id']
        if member not in {'codex', 'dsh', 'claude'}:
            config = configured.get(member)
            if not config or not config['enabled']:
                raise ValueError('成员配置不存在或已停用')
            if config['kind'] != 'api':
                raise ValueError('通用 CLI 无法保证隔离，不能执行自动文件任务')
            bindings[member] = config_fingerprint(config)
        tasks.append(dict(id=task['id'], provider=member,
                          goal=task['goal']+'\n必要输入：'+str(task['inputs'])+'\n验收条件：'+json.dumps(task['acceptance'],ensure_ascii=False),
                          allowed_paths=task['allowed_paths'], depends_on=task['depends_on']))
    for role in ('planner','integrator','verifier'):
        member = plan.get(role)
        if member in configured:
            bindings[member] = config_fingerprint(configured[member])
    from .completion_contracts import make_contract
    data = dict(completion_contract=make_contract(dict(plan, task_type='files')), allowed_paths=plan['allowed_paths'], tasks=tasks,
                verification_commands=plan['verification_commands'], manual_checks=plan.get('manual_checks', []), agent_bindings=bindings,
                review_provider=plan.get('verifier'), file_integrator=plan.get('integrator'),
                max_workers=plan.get('max_workers',3))
    text = ('# 自动协作文件实施方案\n\n'+json.dumps(plan,ensure_ascii=False,indent=2)
            +'\n\n```ai-council-plan\n'+json.dumps(data,ensure_ascii=False,indent=2)+'\n```')
    from .parallel import parse_execution_plan
    parse_execution_plan(text)
    return text


def validate_file_bindings(plan, agents):
    data = _data(plan)
    configured = {a['id']: a for a in agents or []}
    bindings = data.get('agent_bindings', {})
    if not isinstance(bindings, dict):
        raise ValueError('成员配置批准信息无效')
    members = {t.get('provider') for t in data.get('tasks', [])} - {'codex','dsh','claude'}
    for member in members | set(bindings):
        config = configured.get(member)
        if (not config or not config.get('enabled') or config.get('kind') != 'api'
                or bindings.get(member) != config_fingerprint(config)):
            raise ValueError('成员配置、模型或启用状态已变化，批准失效，请重新规划并批准')
    return configured


def execution_plan_text(plan, settings):
    return bind_file_plan(plan, settings.agents)


def approved_review_provider(plan):
    return _data(plan).get('review_provider')


def approved_file_integrator(plan):
    return _data(plan).get('file_integrator')


def requires_custom_agents(plan):
    if '```ai-council-plan' not in plan:
        return False
    data = _data(plan)
    return bool(data.get('agent_bindings')) or any(
        t.get('provider','codex') not in {'codex','dsh','claude'} for t in data.get('tasks',[]))



def prepare_file_controls(root, plan, *, resume=False):
    """Called by the original file execution gate after its budget/approval checks."""
    from .completion_contracts import freeze_contract, make_contract, validate_contract
    from pathlib import Path
    path=Path(root)/'automatic-plan.json'
    if path.is_symlink() or path.stat().st_size>2*1024*1024: raise ValueError('自动计划大小或路径无效')
    automatic=json.loads(path.read_text(encoding='utf-8'))
    try:
        candidate=dict(automatic, task_type='files')
        contract=make_contract(candidate)
        validate_contract(contract)
    except (KeyError, TypeError, AttributeError, ValueError) as error:
        raise ValueError('自动计划结构损坏，拒绝实施') from error
    embedded=_data(plan).get('completion_contract')
    if embedded is not None and (not isinstance(embedded, dict) or any(embedded.get(k)!=contract[k] for k in ('version','task_type','conditions','sha256'))):
        raise ValueError('批准中的完成条件版本不一致')
    freeze_contract(root, candidate)


def resume_file_controls(root, plan):
    from pathlib import Path
    if not (Path(root)/'completion-contract.json').exists(): return
    from .run_brakes import get_brakes
    from .recovery_records import record_file_recovery
    record_file_recovery(root,plan,allow_pending=True)
    brakes=get_brakes(root)
    for member in list(brakes.snapshot()['members']): brakes.resume(member,authorized=True)
