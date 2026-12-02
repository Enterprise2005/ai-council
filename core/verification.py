"""最小机器验收：在真实沙箱内执行批准命令，产出机器凭证。"""
from __future__ import annotations

import base64
import json
import os
import uuid
from pathlib import Path

from .process_runner import ProcessExecutionError, run_process

ENVIRONMENT_WHITELIST = (
    "PATH", "SystemRoot", "WINDIR", "SystemDrive", "COMSPEC", "PATHEXT",
    "TEMP", "TMP", "USERPROFILE", "HOMEDRIVE", "HOMEPATH", "LOCALAPPDATA",
    "APPDATA", "ALLUSERSPROFILE", "PUBLIC", "PROGRAMDATA", "PROGRAMFILES",
    "PROGRAMFILES(X86)", "PROGRAMW6432", "COMMONPROGRAMFILES",
    "COMMONPROGRAMFILES(X86)", "COMMONPROGRAMW6432", "USERNAME", "USERDOMAIN",
    "CODEX_HOME",
)
_UNSAFE_ARG_CHARS = "&|<>^%!\r\n"
_SCRIPT = (
    'try { [Console]::OutputEncoding = [Text.Encoding]::UTF8 } catch { }',
    '$LASTEXITCODE = 0',
    '$B64 = "__DSH_B64__"',
    '$NONCE = "__DSH_NONCE__"',
    'Write-Output ("DSH_VERIFY_BEGIN_" + $NONCE)',
    '$cmd = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($B64))',
    'try { $ErrorActionPreference = "Stop"; Invoke-Expression $cmd; $dsh = $LASTEXITCODE; if ($null -eq $dsh) { $dsh = 0 }; Write-Output ("DSH_VERIFY_END_" + $NONCE); exit $dsh } catch { [Console]::Error.WriteLine("DSH_VERIFY_EXECUTION_ERROR: " + $_.Exception.Message); exit 1 }',
)


def _source_hashes(project: Path) -> dict:
    from .parallel import _snapshot
    return _snapshot(project, require_git=False)


def _verification_environment() -> dict:
    lookup = {name.upper(): value for name, value in os.environ.items()}
    environment = {}
    for name in ENVIRONMENT_WHITELIST:
        value = lookup.get(name.upper())
        if value is not None:
            environment[name] = value
    environment["PYTHONDONTWRITEBYTECODE"] = "1"
    environment["PYTHONUTF8"] = "1"
    environment["PYTHONIOENCODING"] = "utf-8"
    return environment


def _stdin_script(data: str, nonce: str) -> str:
    script = "\n".join(_SCRIPT)
    return script.replace("__DSH_B64__", data).replace("__DSH_NONCE__", nonce) + "\n"


def _unsafe(value) -> bool:
    return any(character in _UNSAFE_ARG_CHARS for character in str(value))


def _blank_result(command, argv, nonce, *, cancelled=False):
    return {"command": str(command), "argv": list(argv), "nonce": nonce, "exitCode": None,
            "stdout": "", "stderr": "", "timedOut": False, "cancelled": bool(cancelled),
            "executed": False}


def _write_records(record: dict, verification_directory: Path, run_directory: Path) -> None:
    text = json.dumps(record, ensure_ascii=False, indent=2)
    (verification_directory / "machine.json").write_text(text, encoding="utf-8")
    (run_directory / "machine-verification.json").write_text(text, encoding="utf-8")


def _passed(record: dict, commands) -> bool:
    results = record.get("results") or []
    if record.get("environment_blocked") or not commands or len(results) != len(commands):
        return False
    if record.get("sourceHashesBefore") != record.get("sourceHashesAfter"):
        return False
    return all(row.get("executed") and row.get("completed") and row.get("exitCode") == 0
               and not row.get("timedOut") and not row.get("cancelled") for row in results)


_BROWSER_LABEL_PREFIX = "浏览器检查："


def verify_commands_if_present(project, spec, *, run_directory, entry, timeout, cancel_event, emit) -> bool:
    """只执行 spec 中真实存在的自动检查；True 表示至少一个真实自动检查完整通过。

    spec 是 ExecutionPlan：verification_commands / browser_checks 都是 list[str]。
    只有严格等于 f"浏览器检查：{script}" 的命令才被当作浏览器检查标签并排除出 shell
    验收，不做 startswith 之类的宽松匹配。manual_checks 由人工流程处理，这里不看。
    """
    from .browser_verification import run_browser_verification
    from .parallel import EnvironmentBlocked, VerificationFailure, _snapshot

    if isinstance(project, (str, os.PathLike)):
        project = Path(project)
    run_directory = Path(run_directory)
    scripts = [script for script in (spec.browser_checks or []) if isinstance(script, str) and script]
    labels = {_BROWSER_LABEL_PREFIX + script for script in scripts}
    commands = [command for command in (spec.verification_commands or []) if command not in labels]
    if not commands and not scripts:
        return False

    before = _snapshot(project, require_git=False)
    if commands:
        record = run_verification_commands(
            project, commands,
            run_directory=run_directory, entry=entry,
            timeout=timeout, cancel_event=cancel_event, emit=emit,
        )
        if record.get("environment_blocked"):
            raise EnvironmentBlocked(record.get("error") or "机器验收环境受阻，证据不完整")
        if not record.get("passed"):
            raise VerificationFailure(record.get("error") or "机器验收命令未全部通过")
    for script in scripts:
        artifact_directory = run_directory / "browser-verification" / uuid.uuid4().hex
        artifact_directory.mkdir(parents=True, exist_ok=True)
        record = run_browser_verification(
            project, project / script, artifact_directory,
            timeout_seconds=int(timeout()), cancel_event=cancel_event,
            on_log=lambda channel, line: emit("log", stage="browser_verification", channel=channel, line=line),
        )
        status = record.get("status")
        if record.get("cancelled") or status == "cancelled":
            raise RuntimeError(record.get("error") or ("浏览器检查已取消：" + script))
        if record.get("environment_blocked") or status == "environment_blocked":
            raise EnvironmentBlocked(record.get("error") or ("浏览器检查环境受阻：" + script))
        if status != "passed":
            raise VerificationFailure(record.get("error") or ("浏览器检查未通过：" + script))
    after = _snapshot(project, require_git=False)
    if cancel_event is not None and cancel_event.is_set():
        raise RuntimeError("验收已取消")
    if after != before:
        raise VerificationFailure("验收期间源码发生变化，机器证据不可信")
    return True


def run_verification_commands(project, commands, *, run_directory, entry, timeout, cancel_event, emit) -> dict:
    """在沙箱中真实执行 commands，返回机器凭证（含 before/after 源码哈希）。"""
    from .adapters import discover_codex

    run_directory = Path(run_directory)
    if isinstance(project, (str, os.PathLike)):
        project = Path(project)
    approved = list(commands) if isinstance(commands, (list, tuple)) else []
    verification_directory = run_directory / "verification-attempts" / uuid.uuid4().hex
    verification_directory.mkdir(parents=True)
    record = {"passed": False, "environment_blocked": True, "results": [],
              "sourceHashesBefore": {}, "sourceHashesAfter": {}, "error": None}
    try:
        before = _source_hashes(project)
        record["sourceHashesBefore"] = before
        record["sourceHashesAfter"] = before
        try:
            codex = discover_codex(entry)
        except Exception as error:
            codex = None
            record["error"] = "无法定位 Codex 入口：" + repr(error)
        if codex is None:
            record["error"] = record["error"] or "无法定位 Codex 入口：discover_codex 返回 None"
            emit("log", stage="machine_verification", line=record["error"])
        elif not approved:
            record["error"] = "拒绝：批准的验收命令为空，不能由模型判定通过"
            emit("log", stage="machine_verification", line=record["error"])
        else:
            base = [
                str(codex), "sandbox", "-P", "council-check", "-C", str(project), "-c",
                'permissions.council-check={extends=":workspace",filesystem={":minimal"="read",":workspace_roots"={"."="write"}},network={enabled=false}}',
                "-c", 'windows.sandbox="mxc"', "--",
                "powershell.exe", "-NoProfile", "-NonInteractive", "-Command", "-",
            ]
            unsafe = [item for item in [str(project)] + base if _unsafe(item)]
            if unsafe:
                record["error"] = "拒绝：项目路径或 argv 含不安全批处理元字符：" + json.dumps(unsafe, ensure_ascii=False)
                emit("log", stage="machine_verification", line=record["error"])
                for command in approved:
                    record["results"].append(_blank_result(command, base, uuid.uuid4().hex))
            else:
                record["environment_blocked"] = False
                environment = _verification_environment()
                for index, command in enumerate(approved):
                    nonce = uuid.uuid4().hex
                    if cancel_event is not None and cancel_event.is_set():
                        record["results"].append(_blank_result(command, base, nonce, cancelled=True))
                        record["environment_blocked"] = True
                        record["error"] = record["error"] or "机器验收已取消"
                        break
                    seconds = int(timeout())
                    if seconds <= 0:
                        record["environment_blocked"] = True
                        record["error"] = record["error"] or "验收超时配置无效（timeout() 返回 <= 0），不能视为通过"
                        record["results"].append(_blank_result(command, base, nonce))
                        break
                    data = base64.b64encode(str(command).encode("utf-8")).decode("ascii")
                    stdout_text = ""
                    stderr_text = ""
                    exit_code = None
                    timed_out = False
                    cancelled = False
                    result = None
                    emit("log", stage="machine_verification", line="执行验收命令 [" + str(index) + "]：" + str(command))
                    try:
                        result = run_process(
                            base,
                            cwd=project,
                            stdin_text=_stdin_script(data, nonce),
                            timeout_seconds=seconds,
                            cancel_event=cancel_event,
                            on_log=lambda channel, line: emit("log", stage="machine_verification", channel=channel, line=line),
                            environment=environment,
                            inherit_environment=False,
                        )
                    except (ProcessExecutionError, OSError) as error:
                        result = getattr(error, "result", None)
                        message = str(error)
                        record["environment_blocked"] = True
                        timed_out = "timed out" in message
                        cancelled = "cancel" in message.lower()
                        if "safety limit" in message:
                            record["error"] = record["error"] or "验收输出超过安全上限，证据不完整"
                        record["error"] = record["error"] or "验收进程未能完整取证：" + message
                        if result is None:
                            stderr_text = message
                        emit("log", stage="machine_verification", line="验收命令未能完整取证：" + message)
                    if result is not None:
                        stdout_text = result.stdout or ""
                        stderr_text = result.stderr or ""
                        exit_code = result.exit_code
                        timed_out = timed_out or bool(result.timed_out)
                        cancelled = cancelled or bool(result.cancelled)
                    executed = ("DSH_VERIFY_BEGIN_" + nonce) in stdout_text
                    completed = ("DSH_VERIFY_END_" + nonce) in stdout_text
                    record["results"].append({
                        "command": str(command), "argv": list(base), "nonce": nonce,
                        "exitCode": exit_code, "stdout": stdout_text, "stderr": stderr_text,
                        "timedOut": bool(timed_out), "cancelled": bool(cancelled),
                        "executed": executed, "completed": completed,
                    })
                    if not executed:
                        record["environment_blocked"] = True
                        record["error"] = record["error"] or (
                            "未取得执行凭证（沙箱或 PowerShell 未启动）："
                            + (stderr_text.strip()[:500] or "无输出"))
                    if timed_out or cancelled:
                        record["error"] = record["error"] or "验收命令超时或已取消，不能视为通过"
    except Exception as error:
        record["environment_blocked"] = True
        record["error"] = "机器验收异常：" + repr(error)
        emit("log", stage="machine_verification", line=record["error"])
    finally:
        try:
            record["sourceHashesAfter"] = _source_hashes(project)
        except Exception as error:
            record["environment_blocked"] = True
            record["error"] = record["error"] or ("源码哈希复读失败，证据不完整：" + repr(error))
        if cancel_event is not None and cancel_event.is_set():
            record["environment_blocked"] = True
            record["error"] = record["error"] or "机器验收已取消"
        record["passed"] = bool(_passed(record, approved))
        _write_records(record, verification_directory, run_directory)
    return record
