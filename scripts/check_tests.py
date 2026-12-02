from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
import json, os, re, subprocess, sys, time, uuid
root=Path(__file__).resolve().parents[1]
logs=root/'.runtime/stability-regression'/uuid.uuid4().hex; logs.mkdir(parents=True)
print(f'本轮证据目录: {logs}', flush=True)
temp=root/'.runtime/test-temp'
temp.mkdir(exist_ok=True)
started=time.monotonic()
def run(path):
    command=[sys.executable,'-X','utf8','-B',str(root/'scripts/offline_unittest.py'),'discover','-s','tests','-p',path.name,'-v']
    result=subprocess.run(command,cwd=root,env={**os.environ,'PYTHONUTF8':'1','TEMP':str(temp),'TMP':str(temp)},stdout=subprocess.PIPE,stderr=subprocess.STDOUT,text=True,encoding='utf-8')
    (logs/(path.stem+'.log')).write_text(result.stdout,encoding='utf-8')
    count=re.search(r'Ran (\d+) tests?',result.stdout)
    return {'file':path.name,'exit_code':result.returncode,'tests':int(count[1]) if count else None, 'failures': re.findall(r'^FAIL: (.*)$', result.stdout, re.M), 'errors': re.findall(r'^ERROR: (.*)$', result.stdout, re.M), 'skipped': len(re.findall(r' \.\.\. skipped ', result.stdout)), 'skip_reasons': re.findall(r'^.* \.\.\. skipped .*$', result.stdout, re.M)}
rows=[]
with ThreadPoolExecutor(max_workers=1) as executor:
    futures=[executor.submit(run,path) for path in sorted((root/'tests').glob('test_*.py'))]
    for future in as_completed(futures):
        row=future.result(); rows.append(row)
        print(json.dumps(row),flush=True)
        (logs/'progress.json').write_text(json.dumps(rows,ensure_ascii=False,indent=2),encoding='utf-8')
summary={'tests':sum(row['tests'] or 0 for row in rows),'files':len(rows),'failed_files':[row['file'] for row in rows if row['exit_code']],'duration_seconds':round(time.monotonic()-started,2),'results':rows}
(logs/'summary.json').write_text(json.dumps(summary,ensure_ascii=False,indent=2),encoding='utf-8')
print(json.dumps({key:value for key,value in summary.items() if key!='results'}),flush=True)
sys.exit(bool(summary['failed_files']))
