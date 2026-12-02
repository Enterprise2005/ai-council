from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
import time
import tomllib
import uuid
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Callable

from .process_runner import ProcessExecutionError, ProcessResult, run_process


LogCallback = Callable[[str, str], None]


@dataclass(slots=True)
class StageResult:
    provider: str
    text: str
    process: ProcessResult
    session_id: str | None = None
    usage: dict | None = None
    model: str | None = None
    model_source: str = "not_reported"
    version: str | None = None
    call_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    agent_snapshot: dict | None = None
    requested_model: str | None = None


@lru_cache(maxsize=8)
def _binary_version(executable: str) -> str | None:
    try:
        result = subprocess.run(
            [executable, "--version"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        value = result.stdout.strip()
        return value[:200] if result.returncode == 0 and value else None
    except (OSError, subprocess.SubprocessError):
        return None


CODEX_ENTRIES = {
    "astra": ("codex.cmd", "gpt-6-astra", "a6api-astra"),
    "sol": ("codex-sol.cmd", "gpt-6.1-sol", "a6api-sol"),
}


def discover_codex(entry: str = "astra") -> Path | None:
    if entry not in CODEX_ENTRIES:
        raise ValueError("未知 Codex 入口")
    command = CODEX_ENTRIES[entry][0]
    if entry == 'astra' and not shutil.which(command) and not (Path(r'D:\Codex\shim') / command).is_file():
        command = 'codex-astra.cmd'
    found = shutil.which(command)
    candidate = Path(found) if found else Path(r"D:\Codex\shim") / command
    return candidate if candidate.is_file() else None


def _codex_provider_args(executable: Path, entry: str) -> list[str]:
    # shortcut: supports the installed launcher layout; update if its CODEX_HOME moves.
    config = executable.parent.parent / "home" / "config.toml"
    provider_name = CODEX_ENTRIES[entry][2]
    try:
        provider = tomllib.loads(config.read_text(encoding="utf-8"))["model_providers"][provider_name]
        auth = provider["auth"]
        if auth["command"].lower() != "cmd" or auth["args"][:2] != ["/c", "type"] or len(auth["args"]) != 3:
            raise ValueError("不支持的凭据读取命令")
        key_path = Path(auth["args"][2])
        if key_path.resolve().parent != (config.parent.parent / "creds").resolve() or not key_path.is_file():
            raise ValueError("凭据文件必须位于 Codex 的 creds 目录")
        values = {key: provider[key] for key in ("name", "base_url", "wire_api")}
        values["auth.command"] = "cmd"
        values["auth.args"] = auth["args"]
        if "timeout_ms" in auth:
            values["auth.timeout_ms"] = auth["timeout_ms"]
        args = []
        for key, value in values.items():
            args.extend(["--config", f"model_providers.{provider_name}.{key}={json.dumps(value)}"])
        return args
    except (OSError, KeyError, TypeError, ValueError):
        raise RuntimeError("无法读取所选 Codex 服务配置或凭据文件；请检查本机 CLI 配置") from None


def discover_dsh() -> tuple[Path | None, Path | None]:
    executable = Path(
        os.environ.get(
            "DSH_DESKTOP_EXE",
            r"D:\DeepSeekHarness\DSH Desktop\DSH Desktop.exe",
        )
    )
    cli = Path(
        os.environ.get(
            "DSH_DESKTOP_CLI",
            str(executable.parent / "resources" / "app" / "lib" / "desktop-cli.js"),
        )
    )
    return (executable if executable.is_file() else None, cli if cli.is_file() else None)


def discover_claude() -> Path | None:
    override = os.environ.get("CLAUDE_CODE_EXE")
    candidates: list[Path] = []
    if override:
        candidates.append(Path(override))
    found = shutil.which("claude")
    if found and Path(found).suffix.lower() == ".exe":
        candidates.append(Path(found))
    app_data = Path(os.environ.get("APPDATA", ""))
    candidates.append(
        app_data
        / "npm"
        / "node_modules"
        / "@anthropic-ai"
        / "claude-code"
        / "bin"
        / "claude.exe"
    )
    candidates.append(Path.home() / ".local" / "bin" / "claude.exe")
    for path in candidates:
        try:
            if path.is_file():
                return path
        except OSError:
            continue
    return None


CLAUDE_ENV_KEYS = {
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "ANTHROPIC_BASE_URL",
    "ANTHROPIC_DEFAULT_HAIKU_MODEL",
    "ANTHROPIC_DEFAULT_OPUS_MODEL",
    "ANTHROPIC_DEFAULT_SONNET_MODEL",
    "ANTHROPIC_MODEL",
    "CLAUDE_CODE_EFFORT_LEVEL",
    "CLAUDE_CODE_MAX_OUTPUT_TOKENS",
    "CLAUDE_CODE_SUBAGENT_MODEL",
}


def _claude_environment() -> dict[str, str]:
    environment = {
        "NO_COLOR": "1", "TERM": "dumb",
        "CLAUDE_CODE_MAX_OUTPUT_TOKENS": os.environ.get("CLAUDE_CODE_MAX_OUTPUT_TOKENS", "64000"),
    }
    settings_path = Path.home() / ".claude" / "settings.json"
    try:
        settings = json.loads(settings_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return environment
    configured = settings.get("env", {})
    if not isinstance(configured, dict):
        return environment
    for key, value in configured.items():
        if key in CLAUDE_ENV_KEYS and isinstance(value, str):
            environment[key] = value
    return environment


def _redact_sensitive(text: str) -> str:
    text = re.sub(r"(?i)Bearer\s+[^\s\"']+", "Bearer [REDACTED]", text)
    text = re.sub(r"(?i)\bsk-[A-Za-z0-9_-]{8,}", "[REDACTED]", text)
    return re.sub(
        r'''(?i)(\b(?:ANTHROPIC_(?:AUTH_TOKEN|API_KEY)|api[_-]?key)["']?\s*[:=]\s*)(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[^\s,;"']+)''',
        r"\1[REDACTED]",
        text,
    )


def _parse_json_lines(raw: str) -> list[dict]:
    events: list[dict] = []
    # JSONL uses LF framing; Unicode separators inside strings are data.
    for line in raw.split('\n'):
        line = line.strip()
        if not line:
            continue
        try:
            value = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            events.append(value)
    return events


def _run_codex_with_sandbox(
    prompt: str,
    *,
    project: Path,
    sandbox: str,
    timeout_seconds: int,
    cancel_event: threading.Event,
    entry: str = "astra",
    on_log: LogCallback | None = None,
    reasoning_effort: str = "default",
    model: str | None = None,
) -> StageResult:
    from .settings import validate_reasoning_effort
    validate_reasoning_effort(reasoning_effort)
    requested_model = model or CODEX_ENTRIES[entry][1]
    executable = discover_codex(entry)
    if executable is None:
        raise RuntimeError("所选 Codex 入口不可用，请检查 codex.cmd / codex-sol.cmd 安装与 PATH。")

    args = [
        str(executable),
        "exec",
        "--ephemeral",
        "--ignore-user-config",
        "--config",
        'windows.sandbox="mxc"',
        "--skip-git-repo-check",
        "--sandbox",
        sandbox,
        "--cd",
        str(project),
        "--json",
        "-",
    ]
    if sandbox == "workspace-write":
        args[2:2] = ["--config", "sandbox_workspace_write.network_access=false"]
    args[2:2] = _codex_provider_args(executable, entry)
    args[2:2] = ["--ignore-rules", "--config", f"model_provider={CODEX_ENTRIES[entry][2]}",
                 "--config", f"model={requested_model}",
                 "--config", "features.plugins=false", "--config", "features.apps=false",
                 "--config", "features.multi_agent=false", "--config", 'web_search="disabled"']
    if reasoning_effort != "default":
        args[2:2] = ["--config", f'model_reasoning_effort="{reasoning_effort}"']
    # Batch launchers expand shell syntax even with shell=False.
    if any(any(char in arg for char in '&|<>^%!\r\n') for arg in args):
        raise ValueError("Codex 批处理入口的路径或配置包含不支持的命令行特殊字符")
    result = run_process(
        args,
        cwd=project,
        stdin_text=prompt,
        timeout_seconds=timeout_seconds,
        cancel_event=cancel_event,
        on_log=on_log,
        environment={"CODEX_MODEL": requested_model, "CODEX_EFFORT": ""},
    )
    events = _parse_json_lines(result.stdout)
    messages = [
        event.get("item", {}).get("text", "")
        for event in events
        if event.get("type") == "item.completed"
        and event.get("item", {}).get("type") == "agent_message"
        and event.get("item", {}).get("text")
    ]
    if result.exit_code != 0 or not messages:
        diagnostic = result.stderr.strip() or result.stdout[:1000].strip()
        raise ProcessExecutionError(
            f"Codex failed with exit code {result.exit_code}: {diagnostic}",
            result,
        )
    usage_event = next(
        (event for event in reversed(events) if event.get("type") == "turn.completed"),
        {},
    )
    return StageResult(
        "Codex",
        messages[-1],
        result,
        usage=usage_event.get("usage"),
        model=CODEX_ENTRIES[entry][1],
        model_source="selected_launcher",
        version=_binary_version(str(executable)),
    )


def run_codex(
    prompt: str,
    *,
    project: Path,
    timeout_seconds: int,
    cancel_event: threading.Event,
    entry: str = "astra",
    on_log: LogCallback | None = None,
    reasoning_effort: str = "default",
    model: str | None = None,
) -> StageResult:
    return _run_codex_with_sandbox(
        prompt,
        project=project,
        reasoning_effort=reasoning_effort,
        sandbox="read-only",
        model=model,
        timeout_seconds=timeout_seconds,
        cancel_event=cancel_event,
        entry=entry,
        on_log=on_log,
    )


def run_codex_write(
    prompt: str,
    *,
    project: Path,
    timeout_seconds: int,
    cancel_event: threading.Event,
    entry: str = "astra",
    on_log: LogCallback | None = None,
    reasoning_effort: str = "default",
) -> StageResult:
    """Run an isolated Codex session whose only writable workspace is project."""
    return _run_codex_with_sandbox(
        prompt,
        project=project,
        reasoning_effort=reasoning_effort,
        sandbox="workspace-write",
        timeout_seconds=timeout_seconds,
        cancel_event=cancel_event,
        entry=entry,
        on_log=on_log,
    )


def run_dsh(
    prompt: str,
    *,
    runtime_directory: Path,
    timeout_seconds: int,
    cancel_event: threading.Event,
    session_id: str | None = None,
    on_log: LogCallback | None = None,
    reasoning_effort: str = "default",
) -> StageResult:
    from .settings import validate_reasoning_effort
    validate_reasoning_effort(reasoning_effort, "dsh")
    executable, cli = discover_dsh()
    if executable is None or cli is None:
        raise RuntimeError("DSH Desktop headless runner was not found.")
    runtime_directory.mkdir(parents=True, exist_ok=True)

    text_only_patch = Path(__file__).resolve().parent.parent / "dsh-text-only.patch.yml"
    if not text_only_patch.is_file():
        raise RuntimeError(f"DSH text-only policy is missing: {text_only_patch}")

    args = [
        str(executable),
        str(cli),
        "--profile",
        "headless",
        "--patch",
        str(text_only_patch),
        "--json",
    ]
    if reasoning_effort != "default":
        deadline = time.monotonic() + timeout_seconds
        try:
            selection = run_process(
                [str(executable), str(Path(__file__).with_name('dsh_model_config.mjs')), str(cli), str(text_only_patch)],
                cwd=runtime_directory, timeout_seconds=timeout_seconds, cancel_event=cancel_event,
                environment={"ELECTRON_RUN_AS_NODE":"1", "DSH_TELEMETRY_DISABLED":"1"},
            )
            model_config = json.loads(selection.stdout)
            if selection.exit_code != 0 or selection.cancelled or selection.timed_out or not isinstance(model_config, dict) or not model_config.get('provider') or not model_config.get('model'):
                raise ValueError('missing model selection')
        except (ProcessExecutionError, ValueError):
            raise RuntimeError('无法读取 DSH 当前模型配置，已停止调用；请检查 headless 配置及 DSH 安装。') from None
        timeout_seconds = int(deadline - time.monotonic())
        if cancel_event.is_set() or timeout_seconds <= 0:
            raise RuntimeError('读取 DSH 配置期间已取消或超时，未调用模型')
        effort_directory = Path(__file__).resolve().parents[1] / ".runtime" / "dsh-config"
        effort_directory.mkdir(parents=True, exist_ok=True)
        effort_patch = effort_directory / f"dsh-effort-{uuid.uuid4().hex}.patch.yml"
        effort_patch.write_text(
            json.dumps([{'id':'agent-default-model','config':{**model_config,'reasoningEffort':reasoning_effort}}], ensure_ascii=False),
            encoding="utf-8",
        )
        args[-1:-1] = ["--patch", str(effort_patch)]
    if session_id is not None:
        args += ['--session-id', session_id]
    result = run_process(
        args,
        cwd=runtime_directory,
        stdin_text=prompt,
        timeout_seconds=timeout_seconds,
        cancel_event=cancel_event,
        on_log=on_log,
        environment={
            "ELECTRON_RUN_AS_NODE": "1",
            "DSH_PERMISSION_MODE": "read-only",
            "DSH_TELEMETRY_DISABLED": "1",
        },
    )
    events = _parse_json_lines(result.stdout)
    tool_events = [event for event in events if event.get("type") == "tool_call"]
    if tool_events:
        tools = ", ".join(
            sorted({str(event.get("tool", "unknown")) for event in tool_events})
        )
        raise ProcessExecutionError(
            f"DSH text-only policy violation: tool calls were observed ({tools}).",
            result,
        )
    final_event = next((event for event in reversed(events) if event.get("type") == "final"), None)
    session_event = next((event for event in events if event.get("type") == "session"), {})
    usage_event = next(
        (event for event in reversed(events) if event.get("type") == "status" and event.get("usage")),
        {},
    )
    text = final_event.get('text') if final_event is not None else None
    if result.exit_code != 0 or not isinstance(text, str) or not text.strip():
        diagnostic = result.stderr.strip() or result.stdout[:1000].strip()
        raise ProcessExecutionError(
            f"DSH failed with exit code {result.exit_code}: {diagnostic}",
            result,
        )
    return StageResult(
        "DSH",
        text,
        result,
        session_id=session_event.get("sessionId"),
        usage=usage_event.get("usage"),
        model=next(
            (
                str(event.get("model"))
                for event in events
                if isinstance(event.get("model"), str) and event.get("model")
            ),
            None,
        ),
        model_source="response" if any(event.get("model") for event in events) else "not_reported",
    )


def run_claude(
    prompt: str,
    *,
    runtime_directory: Path,
    timeout_seconds: int,
    cancel_event: threading.Event,
    on_log: LogCallback | None = None,
    reasoning_effort: str = "default",
) -> StageResult:
    from .settings import validate_reasoning_effort
    validate_reasoning_effort(reasoning_effort, "claude")
    executable = discover_claude()
    if executable is None:
        raise RuntimeError("Claude Code CLI was not found.")
    runtime_directory.mkdir(parents=True, exist_ok=True)

    args = [
        str(executable),
        "--bare",
        "--print",
        "--output-format",
        "json",
        "--no-session-persistence",
        "--tools",
        "",
        "--strict-mcp-config",
        "--disable-slash-commands",
        "--permission-mode",
        "plan",
        "--prompt-suggestions",
        "false",
    ]

    environment = _claude_environment()
    if reasoning_effort != "default":
        # Claude settings.env overrides process env, so also override it for this invocation.
        args += ["--effort", reasoning_effort, "--settings",
                 json.dumps({"env": {"CLAUDE_CODE_EFFORT_LEVEL": reasoning_effort}})]
        environment["CLAUDE_CODE_EFFORT_LEVEL"] = reasoning_effort

    def safe_log(channel: str, line: str) -> None:
        if on_log:
            on_log(channel, _redact_sensitive(line))

    try:
        result = run_process(
            args,
            cwd=runtime_directory,
            stdin_text=prompt,
            timeout_seconds=timeout_seconds,
            cancel_event=cancel_event,
            on_log=safe_log,
            environment=environment,
        )
    except ProcessExecutionError as error:
        if error.result is not None:
            error.result.stderr = _redact_sensitive(error.result.stderr)
        raise
    result.stderr = _redact_sensitive(result.stderr)
    try:
        payload = json.loads(result.stdout.lstrip("\ufeff"))
    except json.JSONDecodeError as error:
        raise ProcessExecutionError(f"Claude returned invalid JSON: {error}", result) from error
    text = payload.get("result")
    failed = payload.get("is_error") is True or payload.get("subtype") != "success"
    if result.exit_code != 0 or failed or not isinstance(text, str) or not text.strip():
        detail = text if isinstance(text, str) and text.strip() else payload.get("errors")
        diagnostic = _redact_sensitive(str(detail))[:1000] if detail else (
            result.stderr.strip() or _redact_sensitive(str(payload))[:1000]
        )
        raise ProcessExecutionError(
            f"Claude failed with exit code {result.exit_code}: {diagnostic}",
            result,
        )
    model_usage = payload.get("modelUsage")
    model_names = list(model_usage) if isinstance(model_usage, dict) else []
    reported_model = model_names[0] if len(model_names) == 1 else None
    model_source = "response" if len(model_names) == 1 else (
        "ambiguous" if len(model_names) > 1 else "not_reported"
    )
    return StageResult(
        "Claude terminal",
        text.strip(),
        result,
        session_id=payload.get("session_id"),
        usage=payload.get("usage"),
        model=reported_model,
        model_source=model_source,
        version=_binary_version(str(executable)),
    )


def doctor(entry: str = "astra") -> dict:
    codex = discover_codex(entry)
    config_error = None
    if codex:
        try:
            _codex_provider_args(codex, entry)
        except RuntimeError as error:
            config_error = str(error)
    dsh_executable, dsh_cli = discover_dsh()
    claude = discover_claude()
    return {
        "codex_entries": {key: str(path) if (path := discover_codex(key)) else None for key in CODEX_ENTRIES},
        "codex_entry": entry,
        "codex": str(codex) if codex else None,
        "codex_available": bool(codex and not config_error),
        "codex_config_error": config_error,
        "codex_version": _binary_version(str(codex)) if codex else None,
        "dsh_executable": str(dsh_executable) if dsh_executable else None,
        "dsh_cli": str(dsh_cli) if dsh_cli else None,
        "dsh_available": bool(dsh_executable and dsh_cli),
        "claude": str(claude) if claude else None,
        "claude_available": bool(claude and claude.is_file()),
        "claude_version": _binary_version(str(claude)) if claude else None,
        "tkinter_mode": "standard-library",
    }
