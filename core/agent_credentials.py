"""Local API keys protected by the current Windows user's DPAPI key."""
import ctypes
from ctypes import wintypes
import os
from pathlib import Path
import re
import uuid

PREFIX = 'AI_COUNCIL_KEY_'


def _path(reference):
    if not re.fullmatch(PREFIX + r'[0-9a-f]{32}', reference):
        raise ValueError('无效的本机密钥引用')
    return Path(__file__).resolve().parents[1] / '.runtime' / 'agent-keys' / reference


def _crypt(data, decrypt=False):
    if os.name != 'nt':
        raise ValueError('本机密钥保存需要 Windows；其他系统请使用环境变量')
    class Blob(ctypes.Structure):
        _fields_ = [('size', wintypes.DWORD), ('data', ctypes.POINTER(ctypes.c_ubyte))]
    buffer = ctypes.create_string_buffer(data)
    source = Blob(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ubyte)))
    output = Blob()
    crypt32 = ctypes.WinDLL('crypt32', use_last_error=True)
    kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p
    operation = crypt32.CryptUnprotectData if decrypt else crypt32.CryptProtectData
    operation.argtypes = [ctypes.POINTER(Blob), ctypes.c_void_p, ctypes.c_void_p,
                         ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(Blob)]
    operation.restype = wintypes.BOOL
    if not operation(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(output)):
        raise ValueError('Windows 密钥加解密失败，请重新填写密钥')
    try:
        return ctypes.string_at(output.data, output.size)
    finally:
        kernel32.LocalFree(output.data)


def save_key(reference, value):
    if not value or any(c in value for c in '\r\n\0'):
        raise ValueError('密钥不能为空或含控制字符')
    path = _path(reference)
    encrypted = _crypt(value.encode('utf-8'))
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + '.' + uuid.uuid4().hex)
    try:
        temporary.write_bytes(encrypted)
        from .execution_state import _replace_file
        _replace_file(temporary, path)
    finally:
        from .execution_state import cleanup_temporary
        cleanup_temporary(temporary)


def resolve_key(reference):
    if reference.startswith(PREFIX) and re.fullmatch(PREFIX + r'[0-9a-f]{32}', reference):
        try:
            return _crypt(_path(reference).read_bytes(), decrypt=True).decode('utf-8')
        except OSError:
            raise ValueError('本机密钥不存在，请重新填写密钥') from None
    return os.environ.get(reference, '')
