"""Offline unittest entry: native model invocations fail before process creation."""
import ntpath
import re
import ctypes
import os
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
_original_popen = subprocess.Popen

def validate_command(args):
    if isinstance(args, (list, tuple)):
        parts = [str(item) for item in args]
    elif os.name == 'nt':
        count = ctypes.c_int()
        parse = ctypes.windll.shell32.CommandLineToArgvW
        parse.argtypes = [ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_int)]
        parse.restype = ctypes.POINTER(ctypes.c_wchar_p)
        argv = parse(str(args), ctypes.byref(count))
        if not argv: raise RuntimeError('Offline test cannot parse process command')
        try:
            parts = [argv[index] for index in range(count.value)]
        finally:
            ctypes.windll.kernel32.LocalFree(ctypes.cast(argv, ctypes.c_void_p))
    else:
        import shlex
        parts = shlex.split(str(args))
    parts = [part.strip('"') for part in parts]
    # Inspect executable/script names, not fixture payloads or project directory names.
    names = [ntpath.basename(part).lower() for part in parts if not any(c in part for c in ('\n', ';', '{', '}'))]
    native = any(re.fullmatch(r'(codex(?:-sol|-astra)?|claude|dsh|deepseek|desktop-cli)(?:\.cmd|\.exe|\.js)?', name) for name in names)
    config_helper = str(Path(__file__).resolve().parents[1]/'core'/'dsh_model_config.mjs')
    native_index = next((index for index, part in enumerate(parts)
                         if re.fullmatch(r'(codex(?:-sol|-astra)?|claude|dsh|deepseek|desktop-cli)(?:\.cmd|\.exe|\.js)?', ntpath.basename(part).lower())), None)
    tail = parts[native_index+1:] if native_index is not None else []
    safe = tail in (['--version'], ['--help']) or (len(parts) > 1 and parts[1] == config_helper)
    sandbox = (native_index is not None and ntpath.basename(parts[native_index]).lower().startswith('codex')
               and bool(tail) and tail[0] == 'sandbox' and 'exec' not in tail)
    if native and not safe and not sandbox:
        raise RuntimeError('Offline test blocked a native model process')

def guarded_popen(args, *positional, **kwargs):
    validate_command(args)
    return _original_popen(args, *positional, **kwargs)

def audit_guard(event, values):
    if event == 'subprocess.Popen': validate_command(values[1])

if __name__ == '__main__':
    sys.addaudithook(audit_guard)
    unittest.main(module=None)
