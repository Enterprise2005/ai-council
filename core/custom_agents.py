"""Text-only custom agents; secrets are resolved only when executing.

API contracts checked against the official OpenAI/Anthropic Python SDK sources:
github.com/openai/openai-python (chat/completions/completions.py, responses/responses.py)
github.com/anthropics/anthropic-sdk-python (messages/messages.py, _client.py).
"""
from __future__ import annotations

import json
import http.client
import os
import re
import shutil
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path


FIELDS = {
    'id', 'name', 'kind', 'enabled', 'model', 'timeout_seconds', 'max_output_tokens',
    'max_output_chars', 'executable', 'args', 'env', 'protocol', 'base_url', 'api_key_env',
}
ENDPOINTS = {'chat_completions': '/chat/completions', 'responses': '/responses', 'anthropic': '/messages'}
ENV_NAME = re.compile(r'[A-Za-z_][A-Za-z0-9_]*\Z')
SHELLS = {'cmd', 'command', 'powershell', 'pwsh', 'sh', 'bash', 'dash', 'ash', 'zsh',
          'ksh', 'csh', 'tcsh', 'fish', 'nu', 'wscript', 'cscript', 'mshta'}
MAX_RESPONSE_BYTES = 16 * 1024 * 1024


API_DIAGNOSTICS = {
    'authentication': '认证失败；请检查密钥及访问权限。',
    'model': '模型不可用；服务错误码指示模型不存在或当前无权使用，请核对模型 ID 与权限。',
    'rate_limit': '服务限流；请稍后重试并检查配额。',
    'protocol': '地址或协议响应错误；请核对端点与所选协议。',
    'not_found': '服务返回 404，无法确定是地址、协议还是模型不可用；请核对服务文档。',
    'request': '请求被拒绝；服务证据不足，请核对协议、模型及参数。',
    'server': '服务返回错误；请检查服务可用性。',
    'network': '网络连接失败；请检查网络、代理和证书。',
    'timeout': '请求超时；未获得完整结果。',
    'incomplete': '输出未完成；请检查输出限制及协议响应。',
}


def _api_error_code(status, body):
    if status in (401, 403):
        return 'authentication'
    if status == 429:
        return 'rate_limit'
    if status >= 500:
        return 'server'
    try:
        error = json.loads(body).get('error', {})
        codes = [error.get('code'), error.get('type')] if isinstance(error, dict) else []
    except (ValueError, AttributeError):
        codes = []
    known = {'model_not_found': 'model', 'model_not_available': 'model',
             'invalid_api_key': 'authentication', 'authentication_error': 'authentication',
             'permission_error': 'authentication', 'rate_limit_exceeded': 'rate_limit',
             'rate_limit_error': 'rate_limit', 'unsupported_protocol': 'protocol',
             'invalid_endpoint': 'protocol'}
    for code in codes:
        if isinstance(code, str) and code in known:
            return known[code]
    return 'not_found' if status == 404 else 'protocol' if status in (301, 302, 307, 308, 405) else 'request'


def _endpoint(config):
    value = config.get('base_url', '')
    try:
        parsed = urllib.parse.urlsplit(value)
        valid = (parsed.scheme in ('http', 'https') and parsed.hostname and parsed.port != 0
                 and not parsed.username and not parsed.password and not parsed.query
                 and not parsed.fragment and '?' not in value and '#' not in value
                 and not any(ord(c) < 33 for c in value) and '\\' not in value)
    except ValueError:
        valid = False
    if not valid:
        raise ValueError('Base URL 必须为无凭据、查询参数和片段的 HTTP(S) 地址')
    suffix = ENDPOINTS[config.get('protocol', 'chat_completions')]
    path = parsed.path.rstrip('/')
    for endpoint in ENDPOINTS.values():
        if path.endswith(endpoint):
            if endpoint != suffix:
                raise ValueError('Base URL 完整端点与所选协议不一致')
            return value.rstrip('/')
    return value.rstrip('/') + suffix


def validate_agent(config: dict, *, execution: bool = False) -> None:
    """Validate safe storage, or required local execution fields; never make a request."""
    from .adapters import _redact_sensitive
    from .agent_credentials import resolve_key
    if not isinstance(config, dict) or set(config) - FIELDS:
        raise ValueError('Agent 配置包含未知字段；不支持保存明文密钥')
    if not isinstance(config.get('id'), str) or not re.fullmatch(r'[0-9a-f]{32}', config['id']):
        raise ValueError('Agent ID 必须为 UUID hex')
    if config.get('kind') not in ('cli', 'api', 'codex'):
        raise ValueError('Agent kind 必须为 cli、api 或 codex')
    if type(config.get('enabled')) is not bool:
        raise ValueError('enabled 必须为布尔值')
    for key in ('name', 'model', 'executable', 'base_url', 'api_key_env', 'protocol'):
        if key in config and not isinstance(config[key], str):
            raise ValueError(f'{key} 必须为字符串')
    if not config.get('name', '').strip():
        raise ValueError('Agent 名称不能为空')
    for key, maximum in (('timeout_seconds', 3600), ('max_output_tokens', 100000), ('max_output_chars', MAX_RESPONSE_BYTES)):
        if key in config and (type(config[key]) is not int or not 1 <= config[key] <= maximum):
            raise ValueError(f'{key} 必须为 1..{maximum} 的整数')
    args = config.get('args', [])
    if not isinstance(args, list) or any(not isinstance(arg, str) or '\0' in arg for arg in args):
        raise ValueError('args 必须为字符串数组')
    if any(re.search(r'(?i)^(?:--?)?(?:api[-_]?key|auth[-_]?token|access[-_]?token|secret|password|token|authorization)(?:[=:]|$)', arg)
           or _redact_sensitive(arg) != arg for arg in args):
        raise ValueError('CLI 凭据必须使用 env 环境变量引用，不能保存在参数中')
    env = config.get('env', {})
    if not isinstance(env, dict) or any(not isinstance(k, str) or not ENV_NAME.fullmatch(k)
            or not isinstance(v, str) or not ENV_NAME.fullmatch(v) for k, v in env.items()):
        raise ValueError('env 必须将变量名映射到宿主环境变量名')
    if config.get('api_key_env') and not ENV_NAME.fullmatch(config['api_key_env']):
        raise ValueError('api_key_env 必须为宿主环境变量名')
    if config.get('protocol', 'chat_completions') not in ENDPOINTS:
        raise ValueError('不支持的 API 协议')
    if config.get('base_url'):
        _endpoint(config)
    if not execution:
        return
    if not config['enabled']:
        raise ValueError('Agent 已停用')
    if not config.get('name', '').strip() or not config.get('model', '').strip():
        raise ValueError('执行需要名称和模型 ID')
    if config['kind'] == 'api':
        _endpoint(config)
        reference = config.get('api_key_env', '')
        if not reference or not resolve_key(reference):
            raise ValueError('API 密钥环境变量未配置或为空')
        if any(c in resolve_key(reference) for c in '\r\n\0'):
            raise ValueError('API 密钥包含非法控制字符')
    elif config['kind'] == 'codex':
        _codex_entry(config)
    else:
        executable = config.get('executable', '')
        path = Path(executable)
        if path.suffix.lower() in ('.bat', '.cmd', '.ps1', '.sh') or path.stem.lower() in SHELLS:
            raise ValueError('自定义 CLI 不支持 shell 或批处理入口；请选择原生可执行文件')
        if not executable or '\0' in executable or not shutil.which(executable):
            raise ValueError('CLI 可执行文件不存在或无法执行')
        if any(not os.environ.get(reference) for reference in env.values()):
            raise ValueError('CLI 引用的宿主环境变量未设置或为空')


def _codex_entry(config):
    from .adapters import discover_codex
    value = config.get('executable', '').strip()
    name = Path(value).name.lower()
    entries = {'codex-sol': 'sol', 'codex-sol.cmd': 'sol',
               'codex-astra': 'astra', 'codex-astra.cmd': 'astra', 'codex': 'astra', 'codex.cmd': 'astra'}
    if name not in entries:
        raise ValueError('Codex 启动器请填写 codex-sol 或 codex-astra')
    entry = entries[name]
    found = discover_codex(entry)
    if found is None or (Path(value).parent != Path('.') and Path(value).resolve() != found.resolve()):
        raise ValueError('未找到对应的受支持 Codex 启动器，请检查安装位置和 PATH')
    if config.get('args'):
        raise ValueError('Codex 适配自动生成参数，请清空启动参数')
    return entry


def agent_snapshot(config: dict) -> dict:
    """Keep only noncredential fields needed to understand an old call."""
    return {key: config[key] for key in ('id', 'name', 'kind', 'model', 'timeout_seconds',
            'max_output_tokens', 'max_output_chars', 'protocol', 'base_url') if key in config}


def _redact(value, secrets):
    from core.adapters import _redact_sensitive
    if isinstance(value, str):
        for secret in sorted(set(secrets), key=len, reverse=True):
            if secret:
                variants = {secret}
                for _ in range(2):
                    variants.update(json.dumps(item, ensure_ascii=ascii_only)[1:-1]
                        for item in list(variants) for ascii_only in (True, False))
                for variant in sorted(variants, key=len, reverse=True):
                    value = value.replace(variant, '[REDACTED]')
        return _redact_sensitive(value)
    if isinstance(value, dict):
        return {_redact(k, secrets): _redact(v, secrets) for k, v in value.items()}
    if isinstance(value, list):
        return [_redact(v, secrets) for v in value]
    return value


def _safe_process(process, secrets):
    process.args = []
    process.stdout = _redact(process.stdout, secrets)
    process.stderr = _redact(process.stderr, secrets)
    return process


def _environment():
    # Pass platform essentials, rather than unrelated provider credentials, to custom executables.
    return {name: os.environ[name] for name in ('SYSTEMROOT', 'WINDIR', 'PATH', 'PATHEXT',
            'TEMP', 'TMP', 'HOME', 'USERPROFILE', 'LANG') if name in os.environ}


def _payload(config, prompt):
    protocol = config.get('protocol', 'chat_completions')
    payload = {'model': config['model']}
    limit = config.get('max_output_tokens', 4096)
    if protocol == 'responses':
        payload.update(input=prompt, max_output_tokens=limit)
    else:
        payload['messages'] = [{'role': 'user', 'content': prompt}]
        payload['max_tokens' if protocol == 'anthropic' else 'max_completion_tokens'] = limit
    return payload


def _extract(payload, protocol):
    if not isinstance(payload, dict) or payload.get('error'):
        raise ValueError('API 返回错误或非对象响应')
    if protocol == 'chat_completions':
        choices = payload.get('choices')
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            raise ValueError('API 缺少 choices')
        if choices[0].get('finish_reason') not in (None, 'stop'):
            raise ValueError('API 回答未完成：输出受限或要求了不支持的工具调用')
        message = choices[0].get('message')
        if isinstance(message, dict) and (message.get('tool_calls') or message.get('function_call')):
            raise ValueError('API 回答未完成：要求了不支持的工具调用')
        content = message.get('content') if isinstance(message, dict) else None
        if isinstance(content, list):
            content = '\n'.join(item['text'] for item in content if isinstance(item, dict)
                                and item.get('type') == 'text' and isinstance(item.get('text'), str))
    elif protocol == 'responses':
        if payload.get('status') not in (None, 'completed'):
            raise ValueError('API Responses 未完成')
        for item in payload.get('output', []):
            if isinstance(item, dict) and (item.get('status') not in (None, 'completed')
                    or str(item.get('type', '')).endswith('_call')):
                raise ValueError('API Responses 未完成：输出未结束或要求了不支持的工具调用')
        content = '\n'.join(part['text'] for item in payload.get('output', [])
            if isinstance(item, dict) and item.get('type') == 'message'
            for part in item.get('content', []) if isinstance(part, dict)
            and part.get('type') == 'output_text' and isinstance(part.get('text'), str))
    else:
        if payload.get('stop_reason') not in (None, 'end_turn', 'stop_sequence'):
            raise ValueError('API 回答未完成：输出受限、暂停或要求了不支持的工具调用')
        if any(isinstance(item, dict) and item.get('type') in ('tool_use', 'server_tool_use')
               for item in payload.get('content', [])):
            raise ValueError('API 回答未完成：要求了不支持的工具调用')
        content = '\n'.join(item['text'] for item in payload.get('content', [])
            if isinstance(item, dict) and item.get('type') == 'text' and isinstance(item.get('text'), str))
    if not isinstance(content, str) or not content.strip():
        raise ValueError('API 未返回文本；工具调用不会执行')
    model = payload.get('model')
    usage = payload.get('usage')
    return content, model if isinstance(model, str) and model else None, usage if isinstance(usage, dict) else None


def run_custom_agent(config: dict, prompt: str, *, project: Path, timeout_seconds: int,
                     cancel_event, on_log=None):
    from core.adapters import StageResult
    from core.agent_credentials import resolve_key
    from core.process_runner import ProcessExecutionError, ProcessResult, run_process
    validate_agent(config, execution=True)
    if config['kind'] == 'codex':
        from core.adapters import run_codex
        result = run_codex(prompt, project=project,
            timeout_seconds=min(timeout_seconds, config.get('timeout_seconds', timeout_seconds)),
            cancel_event=cancel_event, entry=_codex_entry(config), model=config['model'], on_log=on_log)
        if len(result.text) > config.get('max_output_chars', 1000000):
            raise ProcessExecutionError('Agent 输出超过 max_output_chars 上限', result.process)
        result.provider = config['id']
        result.agent_snapshot = agent_snapshot(config)
        result.requested_model = config['model']
        return result
    if not isinstance(prompt, str) or type(timeout_seconds) is not int or timeout_seconds <= 0:
        raise ValueError('提示词必须为文本，超时必须为正整数')
    references = list(config.get('env', {}).values())
    if config.get('api_key_env'):
        references.append(config['api_key_env'])
    secrets = [resolve_key(name) for name in references if resolve_key(name)]
    timeout = min(timeout_seconds, config.get('timeout_seconds', timeout_seconds))
    environment = _environment()
    process = None
    started = time.monotonic()
    output_limit = config.get('max_output_chars', 1000000)

    try:
        if config['kind'] == 'cli':
            args = [config['executable'], *[arg.replace('{model}', config['model']) for arg in config.get('args', [])]]
            if any(secret and secret in arg for secret in secrets for arg in args):
                raise ValueError('CLI 参数不能包含已配置的凭据值')
            environment.update({name: os.environ[reference] for name, reference in config.get('env', {}).items()})
            # shortcut: CLI token counts are advisory; stdout has a hard character and 16 MiB safety limit.
            stdin = prompt + f"\n\n请将回答限制在 {config.get('max_output_tokens', 4096)} tokens 以内。"
        else:
            args = [sys.executable, '-B', str(Path(__file__).resolve()), '--http-worker']
            stdin = json.dumps({'url': _endpoint(config), 'protocol': config.get('protocol', 'chat_completions'),
                'key': resolve_key(config['api_key_env']), 'payload': _payload(config, prompt), 'timeout': timeout + 5})
        # Buffer complete output before logging so split/chunked credentials cannot escape redaction.
        process = run_process(args, cwd=project, stdin_text=stdin, timeout_seconds=timeout,
                              cancel_event=cancel_event, environment=environment, inherit_environment=False,
                              max_output_chars=output_limit if config['kind'] == 'cli' else None)
        if process.exit_code != 0:
            detail = '' if config['kind'] == 'api' else ': ' + process.stderr
            raise ProcessExecutionError(f'自定义 Agent 退出码 {process.exit_code}{detail}', process)
        if config['kind'] == 'cli':
            text, model, usage = process.stdout, None, None
            if not text.strip():
                raise ProcessExecutionError('CLI 未返回文本', process)
        else:
            envelope = json.loads(process.stdout)
            if envelope.get('error'):
                code = envelope.get('diagnostic_code')
                if code not in ('network', 'timeout', 'incomplete', 'protocol'):
                    code = 'protocol'
                raise ProcessExecutionError('API 请求未获得完整响应', process,
                    diagnostic_code=code)
            status = envelope.get('status', 0)
            if not 200 <= status < 300:
                raise ProcessExecutionError(f'HTTP {status}: API 请求被拒绝', process,
                    diagnostic_code=_api_error_code(status, envelope.get('body', '')))
            try:
                payload = json.loads(envelope['body'])
                if isinstance(payload, dict) and payload.get('error'):
                    raise ProcessExecutionError('API 返回错误', process,
                        diagnostic_code=_api_error_code(status, envelope['body']))
                text, model, usage = _extract(payload, config.get('protocol', 'chat_completions'))
            except (ValueError, TypeError, KeyError, AttributeError) as error:
                raise ProcessExecutionError('API 响应不完整或不符合所选协议', process,
                    diagnostic_code='incomplete' if '未完成' in str(error) else 'protocol') from None
            process.stdout = text
        if len(text) > output_limit:
            process.stdout = ''
            raise ProcessExecutionError('Agent 输出超过 max_output_chars 上限', process)
        text, model, usage = _redact(text, secrets), _redact(model, secrets), _redact(usage, secrets)
        _safe_process(process, secrets)
        process.stdout = text
        if on_log:
            if process.stderr:
                on_log('stderr', process.stderr)
            on_log('stdout', text)
        return StageResult(provider=config['id'], text=text, process=process, model=model,
            model_source='response' if model else 'not_reported', usage=usage,
            requested_model=_redact(config['model'], secrets), agent_snapshot=_redact(agent_snapshot(config), secrets))
    except ProcessExecutionError as error:
        if config['kind'] == 'api' and error.result:
            # Failed envelopes may contain arbitrary server secrets, not just the configured key.
            error.result.stdout = error.result.stderr = ''
        if error.result and ('max_output_chars' in str(error) or '16 MiB safety limit' in str(error)):
            # A hard cutoff can split a credential before full-value redaction can match it.
            error.result.stdout = error.result.stderr = ''
        safe = _safe_process(error.result, secrets) if error.result else process
        code = ('timeout' if safe is not None and safe.timed_out else
                error.diagnostic_code or ('incomplete' if 'max_output_chars' in str(error) else None))
        message = _redact(str(error), secrets)
        if config['kind'] == 'api' and code in API_DIAGNOSTICS:
            message += '；' + API_DIAGNOSTICS[code]
        raise ProcessExecutionError(message, safe, diagnostic_code=code) from None
    except Exception as error:
        if process is None:
            process = ProcessResult([], -1, '', '', time.monotonic() - started)
        if config['kind'] == 'api':
            process.stdout = process.stderr = ''
            _safe_process(process, secrets)
            raise ProcessExecutionError('API 响应处理失败', process, diagnostic_code='protocol') from None
        _safe_process(process, secrets)
        raise ProcessExecutionError(_redact(f'自定义 Agent 失败: {error}', secrets), process) from None


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _http_worker():
    """A private, killable process owns the blocking socket; no request threads survive cancellation."""
    try:
        request = json.load(sys.stdin)
        headers = {'Content-Type': 'application/json', 'Accept': 'application/json'}
        if request['protocol'] == 'anthropic':
            headers.update({'x-api-key': request['key'], 'anthropic-version': '2023-06-01'})
        else:
            headers['Authorization'] = 'Bearer ' + request['key']
        req = urllib.request.Request(request['url'], data=json.dumps(request['payload']).encode('utf-8'), headers=headers, method='POST')
        opener = urllib.request.build_opener(_NoRedirect())
        try:
            response = opener.open(req, timeout=request['timeout'])
        except urllib.error.HTTPError as error:
            response = error
        with response:
            raw = response.read(MAX_RESPONSE_BYTES + 1)
            if len(raw) > MAX_RESPONSE_BYTES:
                raise ValueError('API 响应超过 16 MiB 安全上限')
            if response.length not in (None, 0):
                raise http.client.IncompleteRead(raw, response.length)
            result = {'status': response.code, 'body': raw.decode('utf-8')}
    except Exception as error:
        reason = error.reason if isinstance(error, urllib.error.URLError) else error
        code = ('timeout' if isinstance(reason, TimeoutError) else
                'incomplete' if isinstance(reason, (http.client.IncompleteRead, http.client.RemoteDisconnected)) else
                'protocol' if isinstance(reason, (ValueError, UnicodeError)) else 'network')
        result = {'error': 'API 请求失败', 'diagnostic_code': code}
    print(json.dumps(result, ensure_ascii=False))


if __name__ == '__main__' and sys.argv[1:] == ['--http-worker']:
    _http_worker()
