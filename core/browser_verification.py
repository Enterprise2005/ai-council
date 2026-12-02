"""Interpret declarative checks; never execute project-provided host JavaScript."""
from __future__ import annotations

import hashlib
import http.server
import base64
import json
import os
import shutil
import stat
import subprocess
import tempfile
import threading
import time
import urllib.request
import urllib.parse
import mimetypes
from contextlib import contextmanager
from pathlib import Path

from .process_runner import ProcessExecutionError, _terminate_process_tree, run_process
from .task_writers import _relative


class BrowserEnvironmentError(RuntimeError):
    """Installed browser could not provide the local verification channel."""


def browser_preflight() -> dict:
    browser = None
    for executable, suffix in [('msedge', 'Microsoft/Edge/Application/msedge.exe'), ('chrome', 'Google/Chrome/Application/chrome.exe')]:
        candidates = [shutil.which(executable)] + [str(Path(os.environ.get(key, fallback)) / suffix) for key, fallback in [('PROGRAMFILES(X86)', 'C:/Program Files (x86)'), ('PROGRAMFILES', 'C:/Program Files'), ('LOCALAPPDATA', str(Path.home() / 'AppData/Local'))]]
        browser = next((value for value in candidates if value and Path(value).is_file()), None)
        if browser:
            break
    node = shutil.which('node')
    if not node and Path('D:/Node.js/node.exe').is_file():
        node = 'D:/Node.js/node.exe'
    websocket = False
    if node:
        try:
            probe = subprocess.run([node, '-p', 'typeof WebSocket'], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding='utf-8', timeout=3, shell=False, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0) if os.name == 'nt' else 0, env={**os.environ, 'NODE_OPTIONS': '', 'NODE_PATH': ''})
            websocket = probe.returncode == 0 and probe.stdout.strip() == 'function'
        except (OSError, subprocess.TimeoutExpired):
            pass
    return {'available': bool(browser and node and websocket), 'browser': browser, 'node': node, 'node_websocket': websocket}


def _safe_path(path: Path) -> Path:
    path = Path(os.path.abspath(path))
    for item in (path, *path.parents):
        if item.exists() or item.is_symlink():
            info = item.lstat()
            if item.is_symlink() or getattr(info, 'st_file_attributes', 0) & getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 1024):
                raise ValueError(f'Symlink or junction is not allowed: {item}')
    return path.resolve()


def _paths(project, artifacts):
    project, artifacts = _safe_path(Path(project)), _safe_path(Path(artifacts))
    if not project.is_dir():
        raise ValueError('Project must be an existing directory')
    if artifacts == project or project in artifacts.parents or artifacts in project.parents:
        raise ValueError('Artifacts must be outside the project in a separate directory')
    artifacts.mkdir(parents=True, exist_ok=True)
    return project, artifacts


@contextmanager
def _project_server(project):
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            try:
                parts = Path(urllib.parse.unquote(urllib.parse.urlsplit(self.path).path).lstrip('/')).parts
                _relative('/'.join(parts))
                if any(':' in part or part.endswith(('.', ' ')) or part.casefold() in {'.git', 'node_modules', '__pycache__', '..'} for part in parts):
                    raise ValueError('Disallowed path')
                path = _safe_path(project.joinpath(*parts))
                if parts == ('favicon.ico',) and not path.exists():
                    self.send_response(204)
                    self.end_headers()
                    return
                if project not in path.parents or not path.is_file():
                    raise ValueError('Not a project file')
                if any(part.casefold() in {'.git', 'node_modules', '__pycache__'} for part in path.relative_to(project).parts):
                    raise ValueError('Protected project directory')
                data = path.read_bytes()
                self.send_response(200)
                self.send_header('Content-Type', mimetypes.guess_type(path.name)[0] or 'application/octet-stream')
                self.send_header('Content-Length', str(len(data)))
                self.send_header('X-Content-Type-Options', 'nosniff')
                self.send_header('Content-Security-Policy', "default-src 'self' 'unsafe-inline' 'unsafe-eval' data: blob:; connect-src 'self'; form-action 'self'; base-uri 'self'; frame-src 'none'; worker-src 'none'; object-src 'none'; sandbox allow-scripts allow-same-origin allow-forms")
                self.end_headers()
                self.wfile.write(data)
            except (OSError, ValueError):
                self.send_error(404)

        def log_message(self, *_):
            pass

    server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f'http://127.0.0.1:{server.server_port}'
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def _wait_endpoint(process, profile, cancel_event):
    deadline = time.monotonic() + 15
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    while time.monotonic() < deadline:
        if cancel_event is not None and cancel_event.is_set():
            raise RuntimeError('Operation cancelled')
        if process.poll() is not None:
            raise BrowserEnvironmentError('Browser exited before CDP was ready')
        active_port = profile / 'DevToolsActivePort'
        try:
            port = int(active_port.read_text().splitlines()[0])
            if not 1 <= port <= 65535:
                raise ValueError('Invalid browser port')
            endpoint = f'http://127.0.0.1:{port}'
            with opener.open(endpoint + '/json/version', timeout=0.5) as response:
                data = json.load(response)
            if data.get('webSocketDebuggerUrl'):
                return endpoint
        except (OSError, ValueError, IndexError):
            pass
        time.sleep(0.1)
    raise BrowserEnvironmentError('Browser CDP readiness timed out')


@contextmanager
def browser_verification_session(project, artifacts, cancel_event=None):
    project, artifacts = _paths(project, artifacts)
    if cancel_event is not None and cancel_event.is_set():
        raise RuntimeError('Operation cancelled')
    preflight = browser_preflight()
    if not preflight['available']:
        raise BrowserEnvironmentError('Browser verification environment unavailable')
    profile = Path(tempfile.mkdtemp(prefix='browser-profile-', dir=artifacts))
    process = None
    try:
        try:
            process = subprocess.Popen([preflight['browser'], '--headless=new', '--remote-debugging-address=127.0.0.1', '--remote-debugging-port=0', f'--user-data-dir={profile}', '--no-first-run', '--no-default-browser-check', '--disable-background-networking', '--disable-component-update', '--disable-sync', '--disable-default-apps', '--disable-extensions', '--metrics-recording-only', '--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE localhost, EXCLUDE 127.0.0.1', 'about:blank'], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, shell=False, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0) if os.name == 'nt' else 0)
        except OSError as exc:
            raise BrowserEnvironmentError(f'Browser launch unavailable: {exc}') from exc
        endpoint = _wait_endpoint(process, profile, cancel_event)
        with _project_server(project) as origin:
            yield {'browser': preflight['browser'], 'endpoint': endpoint, 'page_url': origin + '/index.html', 'artifacts_directory': str(artifacts), 'profile_directory': str(profile)}
    finally:
        if process is not None:
            _terminate_process_tree(process)
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
        shutil.rmtree(profile, ignore_errors=True)


def _source_hashes(project):
    hashes = {}
    def fail_read(error):
        raise error
    for directory, directories, files in os.walk(project, followlinks=False, onerror=fail_read):
        directories[:] = [name for name in directories if name.casefold() not in {'.git', 'node_modules', '__pycache__'}]
        for name in directories:
            _safe_path(Path(directory) / name)
        for name in files:
            path = Path(directory) / name
            _safe_path(path)
            hashes[path.relative_to(project).as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
    return hashes


def _validate_plan(project, script):
    if script.stat().st_size > 2 * 1024 * 1024:
        raise ValueError('Browser check JSON exceeds 2 MiB')
    plan = json.loads(script.read_text(encoding='utf-8'))
    if not isinstance(plan, dict) or set(plan) != {'page', 'steps'}:
        raise ValueError('Browser check requires only page and steps')

    def local_file(value):
        if not isinstance(value, str) or not value or Path(value).is_absolute() or '\\' in value or ':' in value or '..' in Path(value).parts:
            raise ValueError('Expected a project-relative file path')
        _relative(value)
        path = _safe_path(project / value)
        if project not in path.parents or not path.is_file() or any(part.endswith(('.', ' ')) or part.casefold() in {'.git', 'node_modules', '__pycache__'} for part in Path(value).parts):
            raise ValueError('File is outside approved project sources')
        if any(part.casefold() in {'.git', 'node_modules', '__pycache__'} for part in path.relative_to(project).parts):
            raise ValueError('File is outside approved project sources')
        return path

    page = local_file(plan['page'])
    if page.suffix.lower() not in {'.html', '.htm'}:
        raise ValueError('Browser page must be an HTML file')
    fields = {
        'visible': {'selector'}, 'text': {'selector', 'expected'}, 'includes': {'selector', 'expected'},
        'count': {'selector', 'expected'}, 'attribute': {'selector', 'attribute', 'expected'},
        'click': {'selector'}, 'fill': {'selector', 'value'}, 'select': {'selector', 'value'},
        'key': {'selector', 'value'}, 'viewport': {'width', 'height'},
        'import': {'selector', 'filename', 'fixture', 'text'},
    }
    steps = plan['steps']
    if not isinstance(steps, list) or not 1 <= len(steps) <= 100:
        raise ValueError('Browser check needs 1 to 100 steps')
    assertion = False
    for step in steps:
        if not isinstance(step, dict) or step.get('type') not in fields:
            raise ValueError('Unknown browser step type')
        kind = step['type']
        required = fields[kind] if kind != 'import' else {'selector', 'filename'}
        if not {'name', 'type', *required} <= step.keys() or not step.keys() <= {'name', 'type', *fields[kind]}:
            raise ValueError('Missing or unknown browser step fields')
        if not isinstance(step['name'], str) or not step['name'].strip() or len(step['name']) > 200:
            raise ValueError('Step requires a short name')
        if 'selector' in step and (not isinstance(step['selector'], str) or not step['selector'] or len(step['selector']) > 2000):
            raise ValueError('Step requires a bounded selector')
        if kind in {'text', 'includes', 'attribute', 'fill', 'select', 'key'}:
            key = 'value' if kind in {'fill', 'select', 'key'} else 'expected'
            if not isinstance(step[key], str) or len(step[key]) > 100000:
                raise ValueError('Expected a bounded string')
        if kind == 'attribute' and (not isinstance(step['attribute'], str) or not step['attribute'] or len(step['attribute']) > 200):
            raise ValueError('Invalid attribute name')
        if kind == 'key' and step['value'] not in {'Enter', 'Escape', 'Tab', 'ArrowDown', 'ArrowUp', 'ArrowLeft', 'ArrowRight', 'Backspace', 'Space'}:
            raise ValueError('Unsupported key')
        if kind == 'count' and (type(step['expected']) is not int or not 0 <= step['expected'] <= 100000):
            raise ValueError('Count must be a nonnegative integer')
        if kind == 'viewport' and any(type(step[field]) is not int or not 1 <= step[field] <= 4096 for field in ('width', 'height')):
            raise ValueError('Viewport dimensions must be integers from 1 to 4096')
        if kind == 'import':
            if ('fixture' in step) == ('text' in step) or not isinstance(step['filename'], str) or not step['filename'] or Path(step['filename']).name != step['filename'] or any(char in step['filename'] for char in '\\/:'):
                raise ValueError('Import requires one fixture or text and a plain filename')
            if 'fixture' in step:
                fixture = local_file(step.pop('fixture'))
                if fixture.stat().st_size > 1024 * 1024:
                    raise ValueError('Fixture exceeds 1 MiB')
                content = fixture.read_bytes()
            else:
                content = step.pop('text')
                if not isinstance(content, str):
                    raise ValueError('Fixture text must be a string')
                content = content.encode('utf-8')
                if len(content) > 1024 * 1024:
                    raise ValueError('Fixture text exceeds 1 MiB')
            step['data'] = base64.b64encode(content).decode('ascii')
        assertion = assertion or kind in {'visible', 'text', 'includes', 'count', 'attribute'}
    if not assertion:
        raise ValueError('Browser check needs at least one assertion')
    return plan


_TRUSTED_RUNNER = r"""
const fs = require('node:fs');
(async () => {
  let input = ''; for await (const chunk of process.stdin) input += chunk;
  const config = JSON.parse(input), origin = new URL(config.page_url).origin;
  const targets = await (await fetch(config.endpoint + '/json/list')).json();
  const target = targets.find(t => t.type === 'page');
  if (!target) throw new Error('Browser has no page target');
  const ws = new WebSocket(target.webSocketDebuggerUrl);
  await new Promise((resolve, reject) => {ws.onopen = resolve; ws.onerror = reject;});
  let id = 0; const pending = new Map(), errors = [], checks = [];
  const send = (method, params = {}) => new Promise((resolve,reject) => {
    const key = ++id; pending.set(key,{resolve,reject}); ws.send(JSON.stringify({id:key,method,params}));
  });
  ws.onmessage = async event => {
    const message = JSON.parse(event.data);
    if (message.id) {
      const handler = pending.get(message.id); pending.delete(message.id);
      if (handler) message.error ? handler.reject(new Error(JSON.stringify(message.error))) : handler.resolve(message.result);
    } else if (message.method === 'Runtime.exceptionThrown') {
      errors.push(JSON.stringify(message.params.exceptionDetails));
    } else if (message.method === 'Runtime.consoleAPICalled' && message.params.type === 'error') {
      errors.push(message.params.args.map(a => a.value || a.description || '').join(' '));
    } else if (message.method === 'Log.entryAdded' && message.params.entry.level === 'error') {
      errors.push(message.params.entry.text);
    } else if (message.method === 'Fetch.requestPaused') {
      const p = message.params;
      let allowed = false;
      try {const url = new URL(p.request.url); allowed = url.origin === origin && ['GET','HEAD'].includes(p.request.method);} catch {}
      try {
        if (allowed) await send('Fetch.continueRequest',{requestId:p.requestId});
        else {errors.push('Blocked request: ' + p.request.url); await send('Fetch.failRequest',{requestId:p.requestId,errorReason:'BlockedByClient'});}
      } catch (error) {errors.push(String(error));}
    }
  };
  const evaluate = async expression => {
    const result = await send('Runtime.evaluate',{expression,returnByValue:true,awaitPromise:true});
    if (result.exceptionDetails) throw new Error(JSON.stringify(result.exceptionDetails));
    return result.result.value;
  };
  await send('Page.enable'); await send('Runtime.enable'); await send('Network.enable'); await send('Log.enable');
  await send('Network.setBypassServiceWorker',{bypass:true});
  await send('Network.setBlockedURLs',{urls:['file://*','ws://*','wss://*']});
  await send('Fetch.enable',{patterns:[{urlPattern:'*',requestStage:'Request'}]});
  await send('Browser.setDownloadBehavior',{behavior:'deny'});
  const navigation = await send('Page.navigate',{url:config.page_url});
  if (navigation.errorText) throw new Error(navigation.errorText);
  for (let i=0; i<100; i++) {if(await evaluate('document.readyState === "complete"')) break; await new Promise(r=>setTimeout(r,50));}
  for (const step of config.plan.steps) {
    let observed, passed = true;
    if (step.type === 'viewport') {
      await send('Emulation.setDeviceMetricsOverride',{width:step.width,height:step.height,deviceScaleFactor:1,mobile:false});
      observed = {width:step.width,height:step.height};
    } else {
      observed = await evaluate(`(() => {
        const step = ${JSON.stringify(step)}, elements = document.querySelectorAll(step.selector), element = elements[0];
        if (step.type === 'count') return elements.length;
        if (!element) throw new Error('Missing selector: ' + step.selector);
        if (step.type === 'visible') {const r=element.getBoundingClientRect(),s=getComputedStyle(element); return r.width>0 && r.height>0 && s.visibility!=='hidden' && s.display!=='none';}
        if (step.type === 'text' || step.type === 'includes') return element.textContent;
        if (step.type === 'attribute') return element.getAttribute(step.attribute);
        if (step.type === 'click') {element.click(); return 'clicked';}
        if (step.type === 'key') {element.focus(); return 'focused';}
        if (step.type === 'fill' || step.type === 'select') {
          const prototype=step.type==='select'?HTMLSelectElement.prototype:(element instanceof HTMLTextAreaElement?HTMLTextAreaElement.prototype:HTMLInputElement.prototype);
          Object.getOwnPropertyDescriptor(prototype,'value').set.call(element,step.value);
          element.dispatchEvent(new Event('input',{bubbles:true})); element.dispatchEvent(new Event('change',{bubbles:true})); return element.value;
        }
        if (step.type === 'import') {
          if (!(element instanceof HTMLInputElement) || element.type!=='file') throw new Error('Import needs a file input');
          const bytes=Uint8Array.from(atob(step.data),c=>c.charCodeAt(0)),transfer=new DataTransfer();
          transfer.items.add(new File([bytes],step.filename)); element.files=transfer.files;
          element.dispatchEvent(new Event('change',{bubbles:true})); return element.files[0].name;
        }
      })()`);
      if (step.type === 'key') {
        const keys={Enter:13,Escape:27,Tab:9,ArrowDown:40,ArrowUp:38,ArrowLeft:37,ArrowRight:39,Backspace:8,Space:32};
        const params={key:step.value==='Space'?' ':step.value,windowsVirtualKeyCode:keys[step.value]};
        await send('Input.dispatchKeyEvent',{type:'keyDown',...params}); await send('Input.dispatchKeyEvent',{type:'keyUp',...params});
        observed=step.value;
      }
      if (step.type==='visible') passed=observed===true;
      if (['text','count','attribute'].includes(step.type)) passed=observed===step.expected;
      if (step.type==='includes') passed=typeof observed==='string' && observed.includes(step.expected);
      if (['fill','select'].includes(step.type)) passed=observed===step.value;
    }
    checks.push({name:step.name,passed,evidence:JSON.stringify({type:step.type,observed})});
    await new Promise(r=>setTimeout(r,50));
  }
  const screenshot = await send('Page.captureScreenshot',{format:'png'});
  fs.writeFileSync('screenshot.png',Buffer.from(screenshot.data,'base64'));
  fs.writeFileSync('results.json',JSON.stringify({passed:checks.length>0 && checks.every(c=>c.passed) && errors.length===0,checks,runtimeErrors:errors},null,2));
  ws.close();
})().catch(error => {console.error(error.stack || String(error)); process.exit(1);});
"""


def run_browser_verification(project, script, artifacts, *, timeout_seconds, cancel_event=None, on_log=None) -> dict:
    project, artifacts = _paths(project, artifacts)
    script = _safe_path(Path(script) if Path(script).is_absolute() else project / script)
    if project not in script.parents or not script.is_file():
        raise ValueError('Browser check must be a project-local file')
    _relative(script.relative_to(project).as_posix())
    if timeout_seconds <= 0:
        raise ValueError('Timeout must be positive')
    result = {'passed': False, 'status': 'failed', 'checks': [], 'runtimeErrors': [], 'source_changes': [], 'artifacts_directory': str(artifacts)}
    if script.suffix.lower() != '.json':
        return {**result, 'status': 'environment_blocked', 'error': 'Arbitrary host JavaScript is disabled; use declarative JSON browser checks'}
    before = _source_hashes(project)
    plan = _validate_plan(project, script)
    preflight = browser_preflight()
    if not preflight['available']:
        return {**result, 'status': 'environment_blocked', 'error': 'Installed browser and Node are required', 'preflight': preflight}
    output = artifacts / 'results.json'
    if output.exists():
        _safe_path(output)
        output.unlink()
    _safe_path(artifacts / 'screenshot.png')
    execution = None
    try:
        with browser_verification_session(project, artifacts, cancel_event) as session:
            result['browser'] = session['browser'] if 'browser' in session else preflight['browser']
            page_url = urllib.parse.urljoin(session['page_url'], urllib.parse.quote(plan['page']))
            execution = run_process([preflight['node'], '-e', _TRUSTED_RUNNER], cwd=artifacts, stdin_text=json.dumps({'endpoint': session['endpoint'], 'page_url': page_url, 'plan': plan}), timeout_seconds=timeout_seconds, cancel_event=cancel_event, on_log=on_log, environment={'COUNCIL_BROWSER_ENDPOINT': session['endpoint'], 'COUNCIL_PROJECT_ROOT': str(project), 'COUNCIL_ARTIFACTS_DIR': str(artifacts), 'NODE_OPTIONS': '', 'NODE_PATH': ''})
        _safe_path(output)
        evidence = json.loads(output.read_text(encoding='utf-8'))
        checks = evidence.get('checks')
        errors = evidence.get('runtimeErrors')
        result.update(checks=checks if isinstance(checks, list) else [], runtimeErrors=errors if isinstance(errors, list) else [])
        valid = isinstance(checks, list) and len(checks) == len(plan['steps']) and all(isinstance(check, dict) and check.get('passed') is True and isinstance(check.get('name'), str) and bool(check['name'].strip()) and bool(check.get('evidence')) for check in checks)
        valid = valid and [check['name'] for check in checks] == [step['name'] for step in plan['steps']]
        result['passed'] = execution.exit_code == 0 and evidence.get('passed') is True and valid and errors == []
    except (OSError, ValueError, RuntimeError, AttributeError) as exc:
        result['error'] = str(exc)
        if isinstance(exc, ProcessExecutionError):
            execution = exc.result
        if isinstance(exc, BrowserEnvironmentError):
            result['status'] = 'environment_blocked'
        if cancel_event is not None and cancel_event.is_set():
            result['status'] = 'cancelled'
    finally:
        if execution:
            result.update(exit_code=execution.exit_code, timed_out=execution.timed_out, cancelled=execution.cancelled)
            for name in ('stdout', 'stderr'):
                path = _safe_path(artifacts / f'{name}.log')
                path.write_text(getattr(execution, name), encoding='utf-8')
        try:
            after = _source_hashes(project)
        except (OSError, ValueError) as exc:
            after = {}
            result['passed'] = False
            result['error'] = f'Source integrity check failed: {exc}'
        result['source_changes'] = sorted(name for name in before.keys() | after.keys() if before.get(name) != after.get(name))
        if result['source_changes']:
            result['passed'] = False
        _safe_path(artifacts / 'source_hashes.json').write_text(json.dumps({'before': before, 'after': after}, indent=2), encoding='utf-8')
        if cancel_event is not None and cancel_event.is_set():
            result.update(passed=False, status='cancelled', cancelled=True)
            result.setdefault('error', 'Browser verification cancelled')
        if result['passed']:
            result['status'] = 'passed'
        _safe_path(artifacts / 'verification.json').write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8')
    return result
