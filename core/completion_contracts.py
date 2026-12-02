"""Versioned acceptance criteria; model opinions never become machine evidence."""
import hashlib
import json
from pathlib import Path
from .execution_state import _atomic_write_text, file_lock

NAMES = {'completion-contract.json', 'completion-results.json', 'run-brakes.json', 'recovery-records.json'}


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def safe_path(root, name):
    root = Path(root)
    if name not in NAMES: raise ValueError('证据路径或文件类型无效')
    for p in (root, *root.parents, root / name):
        if p.is_symlink() or getattr(p, 'is_junction', lambda: False)(): raise ValueError('证据路径或文件类型无效')
    return root / name


def read_record(root, name):
    path = safe_path(root, name)
    if not path.exists(): return None
    if not path.is_file() or path.stat().st_size > 2 * 1024 * 1024 or path.stat().st_nlink != 1: raise ValueError('证据版本、来源或大小无效')
    try: data = json.loads(path.read_text(encoding='utf-8'))
    except (ValueError, RecursionError): raise ValueError('证据记录损坏') from None
    if not isinstance(data, dict) or type(data.get('schema_version')) is not int or data['schema_version'] != 1 or data.get('source') != 'desktop-seven-a': raise ValueError('证据版本、来源或大小无效')
    if name == 'completion-contract.json': validate_contract(data)
    if name == 'completion-results.json':
        if (not isinstance(data.get('conditions'),list) or not isinstance(data.get('contract_sha256'),str)
                or any(not isinstance(c,dict) or not isinstance(c.get('id'),str) or c.get('status') not in ('passed','failed','unverified')
                       or c.get('evidence_source') not in ('human','model','machine','not_recorded') for c in data['conditions'])):
            raise ValueError('完成结果结构损坏')
        contract=read_record(root,'completion-contract.json')
        if not contract or data['contract_sha256']!=contract['sha256']: raise ValueError('结果与条件版本不一致')
        expected={c['id']:c for c in contract['conditions']}
        rows=data['conditions']
        if len(rows)!=len(expected) or {r['id'] for r in rows}!=set(expected): raise ValueError('结果条件编号损坏')
        for row in rows:
            authority=expected[row['id']]['authority']
            if row.get('authority')!=authority or (row['evidence_source']=='human' and authority!='human') or (row['evidence_source']=='machine' and authority!='machine'): raise ValueError('结果确认权限不匹配')
            if row['status']=='passed':
                if row['evidence_source'] not in ('human','machine'): raise ValueError('模型自报不能通过')
                try: current=evidence_hash(root,row.get('evidence_path'))
                except (ValueError,OSError): current=None
                if not current or current!=row.get('evidence_sha256'):
                    row.update(status='unverified',note='证据已改变或缺失，原确认过期')
        data['status']='failed' if any(r['status']=='failed' for r in rows) else 'passed' if all(r['status']=='passed' for r in rows) else 'unverified'
    return data


def validate_contract(data):
    conditions=data.get('conditions')
    if (type(data.get('version')) is not int or data['version']!=1 or data.get('task_type') not in ('text','files')
            or not isinstance(conditions,list) or not conditions or len(conditions)>2048
            or any(not isinstance(c,dict) or not isinstance(c.get('id'),str) or not isinstance(c.get('text'),str)
                   or not c['text'].strip() or c.get('authority') not in ('human','machine')
                   or c.get('kind') not in ('acceptance','command','manual') for c in conditions)
            or len({c['id'] for c in conditions})!=len(conditions)
            or digest({k:data[k] for k in ('version','task_type','conditions')}) != data.get('sha256')):
        raise ValueError('完成条件结构或哈希损坏')


def write_record(root, name, data):
    path = safe_path(root, name)
    if path.exists() and (not path.is_file() or path.stat().st_nlink != 1): raise ValueError('证据路径或文件类型无效')
    value = dict(data, schema_version=1, source='desktop-seven-a')
    text = json.dumps(value, ensure_ascii=False, indent=2)
    if len(text.encode()) > 2 * 1024 * 1024: raise ValueError('证据路径或文件类型无效')
    _atomic_write_text(path, text)
    return value


def make_contract(plan):
    if (not isinstance(plan, dict) or not isinstance(plan.get('tasks'), list)
            or any(not isinstance(t, dict) or not isinstance(t.get('id'), str) or not t['id'].strip()
                   or not isinstance(t.get('acceptance'), list) for t in plan['tasks'])
            or any(not isinstance(plan.get(key, []), list) for key in ('verification_commands', 'manual_checks'))):
        raise ValueError('完成条件计划结构损坏')
    conditions = [dict(id=t['id']+':'+str(i+1), task_id=t['id'], text=text, authority='human', kind='acceptance')
                  for t in plan['tasks'] for i,text in enumerate(t['acceptance'])]
    conditions += [dict(id='machine:'+str(i+1), text=text, authority='machine', kind='command')
                   for i,text in enumerate(plan.get('verification_commands', []))]
    conditions += [dict(id='manual:'+str(i+1), text=text, authority='human', kind='manual')
                   for i,text in enumerate(plan.get('manual_checks', []))]
    contract = dict(version=1, task_type=plan['task_type'], conditions=conditions)
    return dict(contract, sha256=digest(contract))


def freeze_contract(root, plan):
    contract = make_contract(plan)
    validate_contract(contract)
    with file_lock(Path(root)/'completion-contract.lock'):
        old = read_record(root, 'completion-contract.json')
        if old and any(old.get(k) != v for k,v in contract.items()): raise ValueError('完成条件版本已改变；必须重新规划并批准')
        return old or write_record(root, 'completion-contract.json', contract)


def text_results(root, contract, tasks, acceptance=None, *, persist=True):
    rows=[]
    for condition in contract['conditions']:
        item=tasks.get(condition.get('task_id'), {})
        status='failed' if item.get('status')=='failed' else 'unverified'
        rows.append(dict(id=condition['id'], status=status, authority=condition['authority'],
            evidence_path='automatic-result.json' if item.get('text') else None,
            evidence_source='model' if item.get('text') else 'not_recorded',
            note='模型文字仅供人工核验；未执行机器检查或人工确认'))
    value = dict(contract_sha256=contract['sha256'],
        status='failed' if any(r['status']=='failed' for r in rows) else 'unverified', conditions=rows,
        model_review=acceptance or None)
    return write_record(root, 'completion-results.json', value) if persist else value



def evidence_hash(root, relative):
    root=Path(root).resolve()
    if not isinstance(relative,str) or not relative or '\\' in relative or ':' in relative: raise ValueError('证据必须是运行目录内相对文件')
    path=root/relative
    if path.is_absolute() and not path.resolve().is_relative_to(root): raise ValueError('证据越界')
    for item in (path, *path.parents):
        if item==root.parent: break
        if item.is_symlink() or getattr(item,'is_junction',lambda:False)(): raise ValueError('证据路径包含链接')
    if not path.is_file() or path.stat().st_size>2*1024*1024 or path.stat().st_nlink!=1: raise ValueError('证据缺失、过大或类型无效')
    return hashlib.sha256(path.read_bytes()).hexdigest()


def confirm_human(root, condition_id, contract_sha256, evidence, *, passed, authorized=False):
    if authorized is not True or type(passed) is not bool: raise ValueError('人工确认需要明确授权')
    with file_lock(Path(root)/'automatic-dispatch.lock'), file_lock(Path(root)/'completion-contract.lock'):
        contract=read_record(root,'completion-contract.json')
        results=read_record(root,'completion-results.json') or (file_results(root) if contract else None)
        if not contract or not results or contract['sha256']!=contract_sha256 or results['contract_sha256']!=contract_sha256: raise ValueError('条件版本已过期')
        ids=[r['id'] for r in results['conditions']]
        if len(set(ids))!=len(ids) or set(ids)!={c['id'] for c in contract['conditions']}: raise ValueError('完成结果条件编号损坏')
        condition=next((c for c in contract['conditions'] if c['id']==condition_id),None)
        if not condition or condition['authority']!='human': raise ValueError('人工不能冒充机器验收')
        sha=evidence_hash(root,evidence)
        row=next(c for c in results['conditions'] if c['id']==condition_id)
        from datetime import datetime
        row.update(status='passed' if passed else 'failed', evidence_source='human', evidence_path=evidence,
                   evidence_sha256=sha, confirmed_at=datetime.now().astimezone().isoformat(), note='用户显式确认，仅表示人工判断')
        results['status']='failed' if any(c['status']=='failed' for c in results['conditions']) else 'passed' if all(c['status']=='passed' for c in results['conditions']) else 'unverified'
        return write_record(root,'completion-results.json',results)


def file_results(root):
    contract=read_record(root,'completion-contract.json')
    if not contract or contract['task_type']!='files': return None
    results=read_record(root,'completion-results.json')
    if not results: results=text_results(root,contract,{},persist=False)
    if results['contract_sha256']!=contract['sha256']: raise ValueError('结果与完成条件版本不符')
    path=Path(root)/'machine-verification.json'
    if not path.exists(): return results
    sha=evidence_hash(root,'machine-verification.json')
    try: machine=json.loads(path.read_text(encoding='utf-8'))
    except (ValueError,RecursionError): raise ValueError('机器验收证据损坏') from None
    if not isinstance(machine,dict) or not isinstance(machine.get('results'),list): raise ValueError('机器验收证据格式损坏')
    receipts=list((Path(root)/'verification-attempts').glob('*/machine.json'))
    if len(receipts)>200: raise ValueError('机器验收尝试记录过多')
    if not any(evidence_hash(root,p.relative_to(Path(root)).as_posix())==sha for p in receipts): raise ValueError('缺少原harness尝试凭证，不接受模型自报')
    rows={r['id']:r for r in results['conditions']}
    if len(rows)!=len(results['conditions']) or set(rows)!={c['id'] for c in contract['conditions']}: raise ValueError('完成结果条件编号损坏')
    for condition in contract['conditions']:
        row=rows[condition['id']]
        if row.get('authority')!=condition['authority']: raise ValueError('完成结果确认权限损坏')
        if condition['kind']!='command': continue
        matching=[r for r in machine['results'] if isinstance(r,dict) and r.get('command')==condition['text']]
        valid=len(matching)==1 and type(matching[0].get('executed')) is bool and matching[0]['executed']
        check=matching[0] if valid else {}
        complete=valid and check.get('completed') is True and type(check.get('exitCode')) is int and not check.get('timedOut') and not check.get('cancelled')
        nonce=check.get('nonce','')
        import re
        complete=complete and isinstance(nonce,str) and bool(re.fullmatch('[0-9a-f]{32}',nonce)) and ('DSH_VERIFY_BEGIN_'+nonce) in check.get('stdout','') and ('DSH_VERIFY_END_'+nonce) in check.get('stdout','')
        same=machine.get('sourceHashesBefore')==machine.get('sourceHashesAfter') and isinstance(machine.get('sourceHashesBefore'),dict)
        row.update(status='passed' if complete and same and check['exitCode']==0 and machine.get('environment_blocked') is False else 'failed' if complete else 'unverified',
                   evidence_source='machine',evidence_path='machine-verification.json',evidence_sha256=sha,note='来自既有harness命令凭证，未在面板执行命令')
    results['status']='failed' if any(c['status']=='failed' for c in results['conditions']) else 'passed' if all(c['status']=='passed' for c in results['conditions']) else 'unverified'
    return results
