from __future__ import annotations

import os
import math
import codecs
import queue
import signal
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Mapping, Sequence


LogCallback = Callable[[str, str], None]
MAX_OUTPUT_BYTES = 16 * 1024 * 1024


@dataclass(slots=True)
class ProcessResult:
    args: list[str]
    exit_code: int
    stdout: str
    stderr: str
    duration_seconds: float
    cancelled: bool = False
    timed_out: bool = False


class ProcessExecutionError(RuntimeError):
    def __init__(self, message: str, result: ProcessResult | None = None, *, diagnostic_code: str | None = None) -> None:
        super().__init__(message)
        self.result = result
        self.diagnostic_code = diagnostic_code


def _terminate_process_tree(process: subprocess.Popen[str]) -> None:
    if process.poll() is not None:
        return
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
                timeout=5,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except (OSError, subprocess.TimeoutExpired):
            pass
    if process.poll() is None:
        process.kill()


def run_process(
    args: Sequence[str],
    *,
    cwd: Path,
    stdin_text: str = "",
    timeout_seconds: int = 600,
    cancel_event: threading.Event | None = None,
    on_log: LogCallback | None = None,
    environment: Mapping[str, str] | None = None,
    inherit_environment: bool = True,
    max_output_chars: int | None = None,
) -> ProcessResult:
    try:
        valid_timeout = type(timeout_seconds) in (int, float) and timeout_seconds > 0 and math.isfinite(timeout_seconds)
    except OverflowError:
        valid_timeout = False
    if not valid_timeout:
        raise ValueError('timeout_seconds must be a finite positive number')
    if (not isinstance(args, Sequence) or isinstance(args, (str, bytes)) or not args
            or any(not isinstance(arg, str) or '\0' in arg for arg in args)):
        raise ValueError('args must be a nonempty sequence of command strings')
    if not isinstance(stdin_text, str):
        raise ValueError('stdin_text must be text')
    if max_output_chars is not None and (type(max_output_chars) is not int or max_output_chars < 1):
        raise ValueError('max_output_chars must be a positive integer')
    if not cwd.is_dir():
        raise ProcessExecutionError(f"Working directory does not exist: {cwd}")
    if cancel_event is not None and cancel_event.is_set():
        raise ProcessExecutionError("Operation cancelled", ProcessResult(
            list(args), -1, "", "", 0.0, cancelled=True))

    env = os.environ.copy() if inherit_environment else {}
    env.update({"PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"})
    if environment:
        env.update(environment)

    # Allocate worker synchronization before there is a child to clean up.
    messages: queue.Queue[tuple[str, str | None]] = queue.Queue(maxsize=128)
    io_errors: queue.SimpleQueue[tuple[str, Exception]] = queue.SimpleQueue()
    collected: dict[str, list[str]] = {"stdout": [], "stderr": []}
    readers_stop = threading.Event()

    creationflags = 0
    if os.name == "nt":
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | 0x4  # CREATE_SUSPENDED

    started = time.monotonic()
    tree = None
    if os.name == 'nt':
        from .process_tree import WindowsProcessTree
        tree = WindowsProcessTree()
    process = None
    try:
        process = subprocess.Popen(
            list(args),
            cwd=str(cwd),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            shell=False,
            creationflags=creationflags,
            bufsize=1,
            start_new_session=os.name != 'nt',
        )
        if tree is not None:
            tree.attach(process)
    except BaseException:
        if tree is not None:
            tree.close()
        if process is not None:
            _terminate_process_tree(process)
            process.wait(timeout=5)
            for stream in (process.stdin, process.stdout, process.stderr):
                stream.close()
        raise

    def terminate_owned_tree():
        if tree is not None:
            tree.terminate()
        else:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        _terminate_process_tree(process)

    def enqueue(message) -> None:
        while not readers_stop.is_set():
            try:
                messages.put(message, timeout=0.1)
                return
            except queue.Full:
                continue

    def read_stream(name: str, stream) -> None:
        try:
            if max_output_chars is not None:
                # read1 returns available bytes without waiting for a newline or a full chunk.
                decoder = codecs.getincrementaldecoder('utf-8')(errors='replace')
                for chunk in iter(lambda: stream.buffer.read1(8192), b''):
                    if readers_stop.is_set():
                        break
                    text = decoder.decode(chunk)
                    if text:
                        enqueue((name, text))
                tail = decoder.decode(b'', final=True)
                if tail and not readers_stop.is_set():
                    enqueue((name, tail))
                return
            # Bound newline-free output before it can bypass the output limit.
            for line in iter(lambda: stream.readline(8192), ""):
                if readers_stop.is_set():
                    break
                enqueue((name, line))
        except Exception as error:
            if not readers_stop.is_set():
                io_errors.put((name, error))
        finally:
            enqueue((name, None))

    readers = []

    def write_stdin() -> None:
        try:
            if process.stdin is not None:
                process.stdin.write(stdin_text)
                process.stdin.flush()
        except Exception as error:
            if stdin_text or not isinstance(error, (BrokenPipeError, OSError)):
                io_errors.put(('stdin', error))
        finally:
            try:
                if process.stdin is not None:
                    process.stdin.close()
            except Exception as error:
                if stdin_text or not isinstance(error, (BrokenPipeError, OSError)):
                    io_errors.put(('stdin', error))

    writer = None

    closed_streams: set[str] = set()
    cancelled = False
    timed_out = False
    output_too_large = False
    output_bytes = 0
    output_chars = 0
    character_limit_exceeded = False
    omitted_log_lines: set[str] = set()
    try:
        for name, stream in (("stdout", process.stdout), ("stderr", process.stderr)):
            reader = threading.Thread(target=read_stream, args=(name, stream), daemon=True)
            readers.append(reader)
            reader.start()
        writer = threading.Thread(target=write_stdin, daemon=True)
        writer.start()
        while process.poll() is None or len(closed_streams) < 2:
            if not io_errors.empty():
                terminate_owned_tree()
            if not timed_out and cancel_event is not None and cancel_event.is_set():
                cancelled = True
                terminate_owned_tree()
            if not cancelled and time.monotonic() - started > timeout_seconds:
                timed_out = True
                terminate_owned_tree()

            try:
                stream_name, line = messages.get(timeout=0.1)
            except queue.Empty:
                continue
            if line is None:
                closed_streams.add(stream_name)
                continue
            line_ended = line.endswith('\n')
            log_fragment = not line_ended and (max_output_chars is not None or len(line) == 8192)
            if max_output_chars is not None and len(line) > max_output_chars - output_chars:
                character_limit_exceeded = True
                terminate_owned_tree()
                line = line[:max(0, max_output_chars - output_chars)]
                log_fragment = True
            output_chars += len(line)
            encoded = line.encode("utf-8", errors="replace")
            remaining = max(0, MAX_OUTPUT_BYTES - output_bytes)
            if len(encoded) > remaining:
                log_fragment = True
                output_too_large = True
                terminate_owned_tree()
                line = encoded[:remaining].decode("utf-8", errors="ignore")
            output_bytes += len(line.encode("utf-8"))
            if line:
                collected[stream_name].append(line)
                if on_log:
                    # A partial line cannot be safely redacted by line-based callers.
                    if stream_name not in omitted_log_lines:
                        if log_fragment:
                            omitted_log_lines.add(stream_name)
                            on_log(stream_name, '[日志行不完整或过长，已隐藏]')
                        else:
                            on_log(stream_name, line.rstrip("\r\n"))
                    if line_ended:
                        omitted_log_lines.discard(stream_name)
    finally:
        # Callback and controller exceptions must not leave a writer running.
        readers_stop.set()
        terminate_owned_tree()
        process.wait(timeout=5)
        if writer is not None and writer.ident is not None:
            writer.join(timeout=1)
        else:
            process.stdin.close()
        for index, stream in enumerate((process.stdout, process.stderr)):
            reader = readers[index] if index < len(readers) else None
            if reader is not None and reader.ident is not None:
                reader.join(timeout=1)
            if reader is None or not reader.is_alive():
                stream.close()

    if cancel_event is not None and cancel_event.is_set():
        cancelled = True
    result = ProcessResult(
        args=list(args),
        exit_code=process.wait(),
        stdout="".join(collected["stdout"]),
        stderr="".join(collected["stderr"]),
        duration_seconds=time.monotonic() - started,
        cancelled=cancelled,
        timed_out=timed_out,
    )
    if cancelled:
        raise ProcessExecutionError("Operation cancelled", result)
    if timed_out:
        raise ProcessExecutionError(f"Process timed out after {timeout_seconds} seconds", result)
    if character_limit_exceeded:
        raise ProcessExecutionError('Process output exceeded max_output_chars limit', result)
    if output_too_large:
        raise ProcessExecutionError("Process output exceeded the 16 MiB safety limit", result)
    if not io_errors.empty():
        channel, error = io_errors.get()
        raise ProcessExecutionError(
            f"Process I/O incomplete ({channel}: {type(error).__name__})", result) from error
    if writer is not None and writer.is_alive():
        raise ProcessExecutionError("Process I/O incomplete (stdin worker did not finish)", result)
    return result
