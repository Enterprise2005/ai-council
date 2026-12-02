"""Append recovery audit evidence without altering original approval or budget."""
from datetime import datetime
from .completion_contracts import read_record, write_record, digest


def begin_recovery(root, previous, binding, *, allow_pending=False):
    if previous['binding'] != binding: raise ValueError('恢复上下文已过期')
    if previous['status']=='completed': raise ValueError('运行已经完成，不能重复应用恢复')
    data=read_record(root,'recovery-records.json') or dict(attempts=[])
    attempts=data.get('attempts')
    if not isinstance(attempts,list) or any(not isinstance(x,dict) or type(x.get('attempt')) is not int for x in attempts): raise ValueError('恢复记录损坏')
    number=previous['attempt']+1
    # The dispatcher holds its run lock and has not advanced the result record.
    if allow_pending and any(x['attempt'] == number and x.get('result') == 'running'
            and x.get('binding') == binding and x.get('previous_result_sha256') == digest(previous)
            for x in attempts) and not any(x['attempt'] > number for x in attempts):
        return data
    if any(x['attempt']>=number for x in attempts): raise ValueError('恢复尝试已记录，拒绝重复应用')
    reused=[k for k,v in previous['tasks'].items() if v['status']=='completed']
    attempts.append(dict(attempt=number,binding=binding,previous_result_sha256=digest(previous),previous_status=previous['status'],
        reason='显式重试未完成任务',action='显式重试请求；UI入口另行确认费用及上下文',
        time=datetime.now().astimezone().isoformat(),reused=reused,
        rerun=[k for k in previous['tasks'] if k not in reused],result='running'))
    return write_record(root,'recovery-records.json',data)


def finish_recovery(root, attempt, status):
    data=read_record(root,'recovery-records.json')
    if data:
        for item in data['attempts']:
            if item['attempt']==attempt: item['result']=status
        write_record(root,'recovery-records.json',data)



def record_file_recovery(root, plan, *, allow_pending=False):
    import json
    from pathlib import Path
    from .completion_contracts import digest, evidence_hash
    evidence_hash(root,'execution-checkpoint.json')
    checkpoint=json.loads((Path(root)/'execution-checkpoint.json').read_text(encoding='utf-8'))
    data=read_record(root,'recovery-records.json') or dict(attempts=[])
    if not isinstance(data.get('attempts'),list) or any(not isinstance(r,dict) for r in data['attempts']): raise ValueError('恢复记录损坏')
    binding=digest(plan)
    fingerprint=digest(checkpoint)
    matches = [r for r in data['attempts'] if r.get('checkpoint_sha256') == fingerprint]
    if matches:
        # A new attempt checkpoint is saved before dispatching any model work.
        if allow_pending and len(matches) == 1 and matches[0].get('binding') == binding:
            return data
        raise ValueError('恢复请求已经应用')
    tasks=checkpoint.get('taskResults',{})
    if not isinstance(tasks,dict): tasks={}
    completed=checkpoint.get('completed',[])
    if not isinstance(completed,list) or any(not isinstance(k,str) for k in completed): raise ValueError('恢复任务记录损坏')
    reused=sorted(completed)
    from .parallel import parse_execution_plan
    all_ids=[t.id for t in parse_execution_plan(plan).tasks]
    cached=[k for k,v in tasks.items() if isinstance(v,dict) and v.get('status')=='generated' and k not in reused]
    data['attempts'].append(dict(attempt=checkpoint.get('attempt',0)+1,binding=binding,checkpoint_sha256=fingerprint,
        previous_status=checkpoint.get('phase','未记录'),previous_status_source='execution-checkpoint.json:phase',reason='原批准链显式文件恢复',action='原恢复入口已复验批准、配置、预算与检查点源码状态',
        reused=reused,cached_pending_validation=cached,rerun=[k for k in all_ids if k not in reused and k not in cached],result='后续调度结果见manifest.json；缓存有效性由原worker继续校验'))
    write_record(root,'recovery-records.json',data)
