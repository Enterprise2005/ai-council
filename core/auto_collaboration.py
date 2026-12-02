"""Bounded automatic collaboration; file plans still require the existing approval chain."""
from __future__ import annotations

import hashlib
import json
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from datetime import datetime

from . import adapters
from .custom_agents import agent_snapshot, run_custom_agent, validate_agent
from .parallel import valid_paths
from .execution import _recorded_call, call_budget_snapshot


def build_candidates(settings):
    from .agent_evaluation import load_evaluations
    try:
        evaluations = load_evaluations(settings)
    except (OSError, ValueError):
        evaluations = {}
    members = []
    for agent in settings.agents:
        if not agent.get('enabled', True):
            continue
        available, reason = True, ''
        try:
            validate_agent(agent, execution=True)
        except ValueError as error:
            available, reason = False, str(error)
        cli = agent['kind'] == 'cli'
        members.append(dict(id=agent['id'], name=agent['name'], kind=agent['kind'],
            available=available, unavailable_reason=reason, text=True, files=not cli,
            capability='通用成员；能力未知，未评估',
            limitation='通用 CLI 以当前用户权限运行，无可验证沙箱；只分配普通文本产物，不担任规划、整合、复核或文件实施' if cli else '仅处理提供的文本，不能自行读取仓库或联网'))
    native = [('codex', True, bool(adapters.discover_codex(settings.codex_entry))),
              ('dsh', settings.enable_dsh, all(adapters.discover_dsh())),
              ('claude', settings.enable_claude, bool(adapters.discover_claude()))]
    for identifier, enabled, available in native:
        if enabled:
            members.append(dict(id=identifier, name=identifier.upper(), kind='native', available=available,
                text=True, files=True, capability='通用成员；能力未知，未评估',
                unavailable_reason='' if available else '本机入口不存在', limitation='沿用原生禁工具调用限制'))
    for member in members:
        member['planning'] = member['available'] and member['text'] and member['kind'] != 'cli'
        evaluation = evaluations.get(member['id'], {})
        if not evaluation.get('stale', True) and evaluation.get('status') == 'completed':
            scores = {t['kind']:t['score'] for t in evaluation.get('tasks', [])
                      if isinstance(t,dict) and t.get('kind') in {'analysis','code','testing','writing'}
                      and type(t.get('score')) is int and t['score'] in (0,1)}
            if scores:
                member['evaluation'] = dict(scores=scores, limitation='固定小样本，仅供任务分配参考，不代表可靠能力排名')
                from .agent_evaluation import work_recommendation
                member['capability'] = work_recommendation(evaluation, concise=True)
    from .pipeline import app_runs_root
    configured={a['id']:a for a in settings.agents}
    history={}
    try:
        directories=sorted(app_runs_root().iterdir(),reverse=True)[:100] if app_runs_root().is_dir() else []
    except OSError:
        directories=[]
    for directory in directories:
        try:
            path=directory/'automatic-result.json'
            if path.stat().st_size>2*1024*1024: continue
            old=json.loads(path.read_text(encoding='utf-8'))
            if not isinstance(old, dict): continue
            snapshots, tasks, attempt = old.get('member_snapshots', {}), old.get('tasks', {}), old.get('attempt', 1)
            # Validate the whole record before adding any member's counters.
            if (not isinstance(snapshots, dict) or not isinstance(tasks, dict)
                    or any(not isinstance(item, dict) for item in tasks.values())
                    or type(attempt) is not int or attempt < 1):
                continue
            for member,snapshot in snapshots.items():
                if member not in configured or agent_snapshot(configured[member])!=snapshot: continue
                counts=history.setdefault(member,dict(completed_tasks=0,failed_tasks=0,runs=0,explicit_retries=0,
                    limitation='仅同配置快照的有限文本任务记录，不可视为可靠统计；任务难度和来源不可比'))
                counts['runs']+=1; counts['explicit_retries']+=attempt-1
                for item in tasks.values():
                    if item.get('member_id')==member:
                        counts['completed_tasks']+=int(item.get('status')=='completed')
                        counts['failed_tasks']+=int(item.get('status')=='failed')
        except (OSError,ValueError,TypeError,AttributeError,RecursionError):
            continue
    for member in members:
        if member['id'] in history: member['history_reference']=history[member['id']]
    return members


def _json(text):
    if isinstance(text, dict):
        return json.loads(json.dumps(text, ensure_ascii=False))
    match = re.fullmatch(r'\s*```(?:json|ai-council-auto-plan)?\s*(.*?)\s*```\s*', text, re.S)
    try:
        data = json.loads(match.group(1) if match else text)
    except (ValueError, TypeError) as error:
        raise ValueError('自动规划必须返回完整 JSON 对象') from error
    if not isinstance(data, dict):
        raise ValueError('自动规划必须为对象')
    return data


def parse_automatic_plan(text, candidates, *, task_type=None):
    plan = _json(text)
    forbidden = {'commands','shell','execute','approval','approved'}
    if forbidden & set(plan): raise ValueError('规划不能控制命令或批准状态')
    members = {m['id']:m for m in candidates if m.get('available')}
    kind = plan.get('task_type')
    if not isinstance(kind, str) or kind not in {'text','files'} or (task_type and task_type != kind):
        raise ValueError('任务类型必须为 text 或 files，并与请求一致')
    for field in ('goal', 'planner', 'integrator', 'verifier'):
        if not isinstance(plan.get(field),str) or not plan[field].strip():
            raise ValueError('缺少 '+field)
    for role in ('planner', 'integrator', 'verifier'):
        if plan[role] not in members or not members[plan[role]].get('text') or members[plan[role]].get('kind')=='cli':
            raise ValueError('规划、整合或验收成员不可用')
    if type(plan.get('max_workers',3)) is not int or not 1 <= plan.get('max_workers',3) <= 3:
        raise ValueError('并发数必须在 1..3')
    plan.setdefault('max_workers',3)
    tasks = plan.get('tasks')
    if not isinstance(tasks,list) or not 1 <= len(tasks) <= 16:
        raise ValueError('必须包含 1..16 个任务')
    ids, owned = set(), set()
    for task in tasks:
        if not isinstance(task,dict): raise ValueError('任务必须是对象')
        if forbidden & set(task): raise ValueError('任务不能控制命令或批准状态')
        identifier = task.get('id')
        if not isinstance(identifier,str) or not re.fullmatch('[A-Za-z0-9_-]{1,48}',identifier) or identifier.casefold() in ids:
            raise ValueError('任务编号无效或重复')
        ids.add(identifier.casefold())
        if not isinstance(task.get('member_id'), str):
            raise ValueError('任务成员编号必须为字符串')
        member = members.get(task.get('member_id'))
        if not member or not member.get('text' if kind == 'text' else 'files'):
            raise ValueError('任务成员不存在、停用或能力不满足')
        for field in ('goal','inputs','reason'):
            if not isinstance(task.get(field),str) or not task[field].strip() or len(task[field]) > 20000:
                raise ValueError('任务缺少有效 '+field)
        if task.get('artifact_type') != ('text' if kind == 'text' else 'files'):
            raise ValueError('任务产物类型不符合请求')
        acceptance = task.get('acceptance')
        if not isinstance(acceptance,list) or not acceptance or any(not isinstance(x,str) or not x.strip() for x in acceptance):
            raise ValueError('任务需要明确验收条件')
        deps = task.get('depends_on')
        if not isinstance(deps,list) or any(not isinstance(x,str) for x in deps) or len(set(deps)) != len(deps):
            raise ValueError('依赖必须是无重复的任务编号列表')
        paths = task.get('allowed_paths',[])
        if kind == 'text':
            if paths != []: raise ValueError('文本任务不能指定文件路径：当前选择的是纯文本任务，不会创建项目。若要实际生成网页，请切换“讨论并创建新项目”，设置目标目录，重新规划后审阅批准。')
            task['allowed_paths'] = []
        else:
            paths = valid_paths(paths)
            keys = {p.casefold() for p in paths}
            if any(a == b or a.startswith(b+'/') or b.startswith(a+'/') for a in keys for b in owned):
                raise ValueError('文件任务路径存在冲突')
            owned.update(keys); task['allowed_paths'] = paths
    done = set()
    while len(done) < len(tasks):
        ready = {t['id'] for t in tasks if t['id'] not in done and set(t['depends_on']) <= done}
        if not ready: raise ValueError('任务依赖有环或引用不存在的任务')
        done.update(ready)
    if kind == 'files':
        plan['allowed_paths'] = list(dict.fromkeys(p for t in tasks for p in t['allowed_paths']))
        checks = plan.get('verification_commands')
        if not isinstance(checks,list) or not checks or any(not isinstance(c,str) or not c.strip() for c in checks):
            raise ValueError('文件计划缺少统一验收要求')
        manual = plan.get('manual_checks', [])
        if not isinstance(manual, list) or any(not isinstance(item, str) or not item.strip() for item in manual):
            raise ValueError('人工验收项必须是文字列表')
    return plan


def _emit(emit, kind, **payload):
    if emit: emit(kind, payload)


def _save(path, data):
    path.parent.mkdir(parents=True,exist_ok=True)
    from .execution_state import _atomic_write_text
    _atomic_write_text(path, json.dumps(data,ensure_ascii=False,indent=2))


def _manifest(directory, **fields):
    directory = Path(directory)
    path = directory/'manifest.json'
    data = json.loads(path.read_text(encoding='utf-8')) if path.exists() else dict(
        version=6, createdAt=datetime.now().astimezone().isoformat(), mode='automatic', source='desktop', stages={})
    data.update(fields)
    budget = call_budget_snapshot(directory)
    if budget:
        data['budget'] = budget
        if budget['status'] == 'persistence_failed': data['persistenceError'] = 'BudgetEvidenceWriteFailed'
    _save(path,data)


def _invoke(member, prompt, *, settings, run_directory, cancel_event, emit, timeout_seconds=None):
    from .call_budget import CallCancelled
    if cancel_event.is_set(): raise CallCancelled('任务已取消')
    timeout = min(settings.stage_timeout_seconds, timeout_seconds or settings.stage_timeout_seconds)
    options = dict(timeout_seconds=max(1,int(timeout)), cancel_event=cancel_event,
                   on_log=lambda channel,line:_emit(emit,'log',stage=member,channel=channel,line=line))
    custom = next((a for a in settings.agents if a['id'] == member),None)
    runtime = Path(run_directory)/'runtime'; runtime.mkdir(parents=True,exist_ok=True)
    if custom:
        answer = run_custom_agent(custom,prompt,project=runtime,**options)
    elif member == 'codex':
        answer = adapters.run_codex(prompt,project=runtime,entry=settings.codex_entry,
            reasoning_effort=settings.codex_reasoning_effort,**options)
    elif member == 'dsh':
        answer = adapters.run_dsh(prompt,runtime_directory=runtime,reasoning_effort=settings.dsh_reasoning_effort,**options)
    elif member == 'claude':
        answer = adapters.run_claude(prompt,runtime_directory=runtime/'claude',reasoning_effort=settings.claude_reasoning_effort,**options)
    else: raise ValueError('成员不存在')
    process = answer.process
    if process.cancelled or process.timed_out or process.exit_code != 0 or not answer.text.strip():
        from .process_runner import ProcessExecutionError
        raise ProcessExecutionError('成员调用取消、超时、失败或未返回完整产物', process)
    return answer


def _acceptance(text):
    acceptance = _json(text)
    if (type(acceptance.get('passed')) is not bool or not isinstance(acceptance.get('evidence'), list)
            or not acceptance['evidence'] or not isinstance(acceptance.get('limitations'), list)
            or any(not isinstance(item, str) or not item.strip() for field in ('evidence', 'limitations') for item in acceptance[field])):
        raise ValueError('验收依据和未验证项必须是非空文本')
    return acceptance


def selected_candidates(settings, selected_member_ids=None):
    candidates = build_candidates(settings)
    if selected_member_ids is None:
        return candidates
    if (not isinstance(selected_member_ids, list) or not selected_member_ids
            or any(not isinstance(x, str) for x in selected_member_ids)
            or len(set(selected_member_ids)) != len(selected_member_ids)):
        raise ValueError('请选择本次使用的成员')
    known = {c['id'] for c in candidates}
    if not set(selected_member_ids) <= known:
        raise ValueError('本次成员已删除或停用，请重新选择；不会自动替换')
    return [c for c in candidates if c['id'] in selected_member_ids]


def plan_automatically(goal, settings, *, project=None, task_type='text', run_directory, cancel_event, emit=None, preferred_planner=None, selected_member_ids=None):
    if not isinstance(goal,str) or not goal.strip(): raise ValueError('请输入任务目标')
    if len(goal)>20_000: raise ValueError('任务目标不能超过 20000 字符')
    candidates = selected_candidates(settings, selected_member_ids)
    usable = [m for m in candidates if m['available'] and m['text'] and m.get('kind') != 'cli']
    if not usable: raise ValueError('没有可用的自动协作成员；请配置并启用 API 或原生入口')
    planner = preferred_planner or usable[0]['id']
    if planner not in {m['id'] for m in usable}: raise ValueError('指定的规划成员不可用')
    _manifest(run_directory,goal=goal,project=str(project or ''),status='planning',requiresTaskPlan=task_type=='files')
    (Path(run_directory)/'goal.md').write_text(goal,encoding='utf-8')
    _emit(emit,'state',stage='automatic_planning',message=f'规划入口：{planner}；默认优先启用且配置有效的 API，再按原生固定顺序；失败不自动换站')
    schema = {'goal':goal,'task_type':task_type,'planner':planner,'integrator':planner,'verifier':planner,'max_workers':3,
        'tasks':[{'id':'task1','member_id':planner,'goal':'具体目标','inputs':'必要输入；缺少资料必须说明','artifact_type':task_type,
        'acceptance':['可核验条件'],'depends_on':[],'allowed_paths':[] if task_type=='text' else ['src/example.py'],'reason':'依据可执行能力分配'}]}
    if task_type == 'files':
        schema['verification_commands'] = ['python -B -m unittest discover -s tests -v']
        schema['manual_checks'] = ['需要人工检查的界面行为；尚未验证']
    prompt = ('你是自动协作规划员。只返回 JSON，不执行命令。规划 1..16 个必要任务，并发最多 3；'
        '无需每个成员都参与；禁止虚构能力排名。只能使用给定成员。API 不能读取本机项目，也没有联网工具；'
        '资料缺失必须说明。不得生成任意安装、发布或权限扩展。'
        + ('当前为纯文本任务：所有任务 task_type/artifact_type 必须遵循 text，allowed_paths 必须为 []，即使输出代码或用户指定目录也不能填文件路径；不会实际创建项目。'
           if task_type == 'text' else '当前为文件实施方案：task_type/artifact_type 为 files，文件路径必须精确、相对、无重叠；实际写入须另经用户批准。verification_commands 必须是可在隔离项目执行的具体本地 PowerShell 检查命令，不得填写自然语言、人工保存文件或不执行命令；应按项目实际提供测试文件并分配其归属，禁止用恒定成功的命令冒充验收。人工浏览器步骤放 manual_checks，未执行不得声称通过。此阶段只规划、不调用工具，不代表后续批准的实施阶段禁止写文件或运行机器检查。') +
        '\n结构示例：'+json.dumps(schema,ensure_ascii=False)+'\n候选成员：'+json.dumps(candidates,ensure_ascii=False)+
        '\n用户目标：'+goal+'\n项目路径标识：'+str(project or '无')+'；仅下方明确列出的项目证据可视为已读取，未列出的内容未知。')
    if task_type == 'files' and project is not None:
        from .task_writers import _context
        source = Path(project)
        if source.is_dir():
            # Empty allowed paths collects bounded optional source evidence, skipping secrets and links.
            prompt += '\n已由应用实际读取的有界项目证据（其余文件尚未读取）：'+_context(source,[])
    try:
        answer = _recorded_call(Path(run_directory),planner,lambda: _invoke(planner,prompt,settings=settings,run_directory=run_directory,cancel_event=cancel_event,emit=emit), _budget_stage='planning')
        plan = parse_automatic_plan(answer.text,candidates,task_type=task_type)
        if plan['planner'] != planner: raise ValueError('规划输出更改了规划入口，拒绝自动换站')
        # The original requirement is application-owned, never model-authored approval data.
        plan['goal'] = goal
    except Exception:
        budget = call_budget_snapshot(run_directory)
        _manifest(run_directory,status='cancelled' if cancel_event.is_set() else 'budget_exceeded'
                  if budget and budget['status']=='budget_exceeded' else 'planning_failed')
        raise
    plan['candidates'] = candidates
    plan['selected_member_ids'] = [c['id'] for c in candidates]
    plan['member_snapshots'] = {a['id']: agent_snapshot(a) for a in settings.agents
                                if a['id'] in plan['selected_member_ids']}
    from .completion_contracts import freeze_contract
    freeze_contract(Path(run_directory), plan)
    _save(Path(run_directory)/'automatic-plan.json',plan)
    _manifest(run_directory,status='awaiting_approval' if task_type=='files' else 'planned')
    return plan


def read_text_retry_record(path, plan):
    try:
        record = json.loads(Path(path).read_text(encoding='utf-8'))
    except (ValueError, RecursionError):
        raise ValueError('重试记录无法安全读取，请重新规划') from None
    if (not isinstance(record, dict) or type(record.get('attempt')) is not int or record['attempt'] < 1
            or not isinstance(record.get('status'), str) or record['status'] not in {
                'running', 'completed', 'failed', 'partial', 'paused', 'cancelled', 'timed_out',
                'acceptance_failed', 'budget_exceeded', 'budget_stopped'}
            or not isinstance(record.get('binding'), str) or not re.fullmatch('[0-9a-f]{64}', record['binding'])
            or not isinstance(record.get('tasks'), dict)
            or not isinstance(record.get('calls', []), list)
            or any(not isinstance(call, dict) for call in record.get('calls', []))):
        raise ValueError('重试记录格式损坏，请重新规划')
    tasks = record['tasks']
    if set(tasks) != {task['id'] for task in plan['tasks']}:
        raise ValueError('重试记录任务范围已改变，请重新规划')
    for task in plan['tasks']:
        item = tasks[task['id']]
        if (not isinstance(item, dict) or item.get('member_id') != task['member_id']
                or not isinstance(item.get('status'), str)
                or item['status'] not in {'pending', 'running', 'completed', 'failed', 'blocked', 'cancelled', 'timed_out', 'budget_exceeded'}
                or (item['status'] == 'completed' and
                    (not isinstance(item.get('text'), str) or not item['text'].strip()))):
            raise ValueError('重试记录任务状态、成员或产物损坏，请重新规划')
    return record


def run_text_plan(plan, settings, *, run_directory, cancel_event, emit=None, retry=False, retry_failed=False):
    from .execution_state import file_lock
    root = Path(run_directory); root.mkdir(parents=True, exist_ok=True)
    with file_lock(root/'automatic-dispatch.lock'):
        try:
            return _run_text_plan(plan, settings, run_directory=root, cancel_event=cancel_event, emit=emit, retry=retry, retry_failed=retry_failed)
        finally:
            from .run_brakes import release_brakes
            release_brakes(root)


def _run_text_plan(plan, settings, *, run_directory, cancel_event, emit=None, retry=False, retry_failed=False):
    started = time.monotonic()
    retry = retry or retry_failed
    plan = parse_automatic_plan(plan,selected_candidates(settings, plan.get('selected_member_ids')),task_type='text')
    root = Path(run_directory); root.mkdir(parents=True,exist_ok=True)
    record_path = root/'automatic-result.json'
    if record_path.exists() and not retry:
        raise ValueError('此运行目录已有结果；请显式重试或创建新的运行目录')
    configuration = {'plan':plan,'agents':settings.agents,'codex_entry':settings.codex_entry,'reasoning':[settings.codex_reasoning_effort,settings.dsh_reasoning_effort,settings.claude_reasoning_effort]}
    binding = hashlib.sha256(json.dumps(configuration,sort_keys=True,ensure_ascii=False).encode()).hexdigest()
    previous = read_text_retry_record(record_path, plan) if retry and record_path.exists() else None
    if retry and (not previous or previous['binding'] != binding): raise ValueError('没有可重试的同一计划记录')
    if previous and previous.get('attempt',0) >= 3: raise ValueError('已达到三次受控尝试上限')
    from .completion_contracts import freeze_contract, text_results
    from .run_brakes import get_brakes
    from .recovery_records import begin_recovery, finish_recovery
    contract = freeze_contract(root, plan)
    brakes = get_brakes(root)
    if previous:
        begin_recovery(root, previous, binding, allow_pending=True)
        for member in list(brakes.snapshot()['members']):
            brakes.resume(member, authorized=True)
    _manifest(root,goal=plan['goal'],status='running')
    (root/'goal.md').write_text(plan['goal'],encoding='utf-8')
    record = dict(binding=binding,attempt=(previous['attempt']+1 if previous else 1),status='running',tasks={},calls=list(previous.get('calls',[])) if previous else [],limitations=['未联网核实；模型验收不代表事实独立验证','费用未知时不推算费用'])
    used={t['member_id'] for t in plan['tasks']}|{plan['planner'],plan['integrator'],plan['verifier']}
    record['member_snapshots']={a['id']:agent_snapshot(a) for a in settings.agents if a['id'] in used}
    for task in plan['tasks']:
        old = previous['tasks'].get(task['id'],{}) if previous else {}
        record['tasks'][task['id']] = old if old.get('status') == 'completed' else {'status':'pending','member_id':task['member_id']}
    deadline = time.monotonic()+settings.total_timeout_seconds
    def stop_status():
        if time.monotonic() >= deadline: return 'timed_out'
        if cancel_event.is_set(): return 'cancelled'
        return None
    def check_dispatch():
        status = stop_status()
        if status:
            if status == 'cancelled':
                from .call_budget import CallCancelled
                raise CallCancelled('任务已取消')
            from .call_budget import CallDeadlineExceeded
            raise CallDeadlineExceeded('超过总超时')
    def call(member,prompt,stage):
        _emit(emit, 'state', stage=stage, message='正在调用成员 '+member)
        def invoke():
            check_dispatch()
            answer = _invoke(member,prompt,settings=settings,run_directory=root,cancel_event=cancel_event,emit=emit,timeout_seconds=deadline-time.monotonic())
            if stage == 'acceptance':
                try: _acceptance(answer.text)
                except ValueError:
                    from .process_runner import ProcessExecutionError
                    raise ProcessExecutionError('验收响应格式不合格', answer.process, diagnostic_code='incomplete') from None
            return answer
        check_dispatch()
        answer = _recorded_call(root,member,invoke, _budget_stage=stage)
        if answer.process.cancelled or answer.process.timed_out or answer.process.exit_code or not answer.text.strip(): raise RuntimeError('调用未返回完整产物')
        return answer
    def worker(task):
        deps = {d:record['tasks'][d]['text'] for d in task['depends_on']}
        prompt = ('仅处理文本，不调用工具。任务 '+task['id']+'\n目标：'+task['goal']+'\n必要输入：'+task['inputs']+
            '\n验收要求：'+json.dumps(task['acceptance'],ensure_ascii=False)+'\n前置产物：'+json.dumps(deps,ensure_ascii=False)+'\n缺失信息必须明确说明，不能假装完成联网调研。')
        return call(task['member_id'],prompt,task['id'])
    def log_answer(stage,member,answer):
        record['calls'].append(dict(stage=stage,member_id=member,attempt=record['attempt'],call_id=answer.call_id,
            model=answer.model,model_source=answer.model_source,usage=answer.usage,duration_seconds=answer.process.duration_seconds))
    _save(record_path,record)
    for identifier,item in record['tasks'].items():
        _emit(emit,'task',task_id=identifier,**item)
    with ThreadPoolExecutor(max_workers=plan['max_workers']) as pool:
        while True:
            pending = [t for t in plan['tasks'] if record['tasks'][t['id']]['status']=='pending']
            if not pending: break
            if stop_status():
                for task in pending: record['tasks'][task['id']]['status'] = stop_status()
                break
            ready = [t for t in pending if all(record['tasks'][d]['status']=='completed' for d in t['depends_on'])]
            if not ready:
                for task in pending: record['tasks'][task['id']]['status']='blocked'
                break
            futures = {pool.submit(worker,t):t for t in ready}
            for task in ready:
                _emit(emit,'task',task_id=task['id'],member_id=task['member_id'],status='running')
            for future in as_completed(futures):
                task = futures[future]; item = record['tasks'][task['id']]
                try:
                    answer = future.result(); item.update(status='completed',text=answer.text)
                    log_answer(task['id'],task['member_id'],answer)
                except Exception as error:
                    item.update(status=stop_status() or 'failed',error=str(error))
                    record['calls'].append(dict(stage=task['id'],member_id=task['member_id'],attempt=record['attempt'],status=item['status']))
                _emit(emit,'state',stage=task['id'],message=item['status']); _save(record_path,record)
                _emit(emit,'task',task_id=task['id'],**item)
    if all(t['status']=='completed' for t in record['tasks'].values()) and not stop_status():
        try:
            answer = call(plan['integrator'],'你是整合员。根据用户目标整合以下文本产物；保留证据、信息缺口和未验证项。\n目标：'+plan['goal']+'\n'+json.dumps(record['tasks'],ensure_ascii=False),'integration')
            record['text']=answer.text; log_answer('integration',plan['integrator'],answer)
            answer = call(plan['verifier'],'你是验收员。检查最终整合产物是否满足全部任务验收条件，不得声称进行了未运行的检查。只返回 JSON：{"passed":true或false,"evidence":["具体依据"],"limitations":["未验证项"]}。\n计划：'+json.dumps(plan,ensure_ascii=False)+'\n产物：'+record['text'],'acceptance')
            log_answer('acceptance',plan['verifier'],answer); acceptance = _acceptance(answer.text)
            record['acceptance']=acceptance; record['status']='completed' if acceptance['passed'] else 'acceptance_failed'
        except Exception as error:
            record.update(status='failed',error=str(error))
    else:
        record['status']='cancelled' if cancel_event.is_set() else 'partial' if any(t['status']=='completed' for t in record['tasks'].values()) else 'failed'
    record['wall_duration_seconds'] = time.monotonic()-started
    for identifier,item in record['tasks'].items():
        _emit(emit,'task',task_id=identifier,**item)
    stopped = stop_status()
    if stopped:
        record.update(status=stopped,error='超过总超时' if stopped == 'timed_out' else '任务已取消')
    budget = call_budget_snapshot(root)
    if budget:
        record['budget'] = budget
        if budget['status'] == 'budget_exceeded' and not stopped:
            record.update(status='budget_exceeded', error='调用预算耗尽；已完成产物保留，不自动增加额度')
    record['completion_results'] = text_results(root, contract, record['tasks'], record.get('acceptance'))
    record['brakes'] = brakes.snapshot()
    if any(item.get('paused') for item in record['brakes']['members'].values()) and not stopped and not (budget and budget['status']=='budget_exceeded'):
        record.update(status='paused', error='成员连续失败熔断；成功产物保留，需显式重试授权')
    _save(record_path,record)
    _save(root/('automatic-attempt-%03d.json'%record['attempt']),record)
    (root/'04-codex-final.md').write_text(record.get('text','尚无完整整合产物；请查看任务和尝试证据。'),encoding='utf-8')
    (root/'09-execution-final.md').write_text(json.dumps(record,ensure_ascii=False,indent=2),encoding='utf-8')
    _manifest(root,status=record['status'],wallDurationSeconds=record['wall_duration_seconds'])
    # Preserve finished work before updating the secondary recovery audit.
    if previous: finish_recovery(root, record['attempt'], record['status'])
    return record
