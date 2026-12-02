from __future__ import annotations

from .execution_state import cleanup_temporary, _replace_file

import json
import os
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path


SCHEMA_VERSION = 1
REASONING_EFFORTS = ("default", "low", "medium", "high", "xhigh", "max", "ultra")
DSH_REASONING_EFFORTS = ("default", "off", "low", "high", "max")
CLAUDE_REASONING_EFFORTS = ("default", "low", "medium", "high", "xhigh", "max")


def validate_reasoning_effort(value: str, provider: str = "codex") -> None:
    choices = {"codex": REASONING_EFFORTS, "dsh": DSH_REASONING_EFFORTS,
               "claude": CLAUDE_REASONING_EFFORTS}[provider]
    if not isinstance(value, str) or value not in choices:
        raise ValueError(f"无效的 {provider} 思考强度")


PROVIDERS = {"codex", "dsh", "claude"}


def active_role_providers(mode: str, roles: dict[str, str]) -> dict[str, str]:
    return {role: provider for role, provider in roles.items() if mode != 'quick' or role != 'reviewer'}


class SettingsConflictError(RuntimeError):
    pass


@dataclass(slots=True)
class AppSettings:
    schema_version: int = SCHEMA_VERSION
    codex_entry: str = "astra"
    codex_reasoning_effort: str = "default"
    dsh_reasoning_effort: str = "default"
    claude_reasoning_effort: str = "default"
    default_mode: str = "standard"
    stage_timeout_seconds: int = 900
    total_timeout_seconds: int = 2400
    output_multiplier: float = 1.0
    enable_dsh: bool = True
    enable_claude: bool = True
    architect_provider: str = "codex"
    critic_provider: str = "dsh"
    reviewer_provider: str = "claude"
    synthesizer_provider: str = "codex"
    agents: list[dict] = field(default_factory=list)


def settings_path() -> Path:
    return Path(__file__).resolve().parents[1] / "settings.json"


def _revision(path: Path) -> int | None:
    try:
        return path.stat().st_mtime_ns
    except OSError:
        return None


def load_settings(path: Path | None = None) -> tuple[AppSettings, int | None]:
    path = path or settings_path()
    if not path.is_file():
        return AppSettings(), None
    try:
        with path.open(encoding="utf-8") as stream:
            revision = os.fstat(stream.fileno()).st_mtime_ns
            content = stream.read()
        raw = json.loads(content)
    except (OSError, json.JSONDecodeError, RecursionError) as error:
        raise ValueError(f"设置文件无法读取：{error}") from error
    if not isinstance(raw, dict):
        raise ValueError("设置文件必须是 JSON 对象")
    for key in ('schema_version', 'schemaVersion', 'stage_timeout_seconds', 'total_timeout_seconds', 'output_multiplier'):
        value = raw.get(key)
        if type(value) is bool or (key != 'output_multiplier' and type(value) is float and not value.is_integer()):
            raise ValueError('设置数值类型无效：' + key)
    try:
        settings = AppSettings(
            schema_version=int(raw.get("schema_version", raw.get("schemaVersion", SCHEMA_VERSION))),
            codex_entry=str(raw.get("codex_entry", "astra")),
            codex_reasoning_effort=raw.get("codex_reasoning_effort", "default"),
            dsh_reasoning_effort=raw.get("dsh_reasoning_effort", "default"),
            claude_reasoning_effort=raw.get("claude_reasoning_effort", "default"),
            default_mode=str(raw.get("default_mode", "standard")),
            stage_timeout_seconds=int(raw.get("stage_timeout_seconds", 900)),
            total_timeout_seconds=int(raw.get("total_timeout_seconds", 2400)),
            output_multiplier=float(raw.get("output_multiplier", 1.0)),
            enable_dsh=raw.get("enable_dsh", True),
            enable_claude=raw.get("enable_claude", True),
            architect_provider=str(raw.get("architect_provider", "codex")),
            critic_provider=str(raw.get("critic_provider", "dsh")),
            reviewer_provider=str(raw.get("reviewer_provider", "claude")),
            synthesizer_provider=str(raw.get("synthesizer_provider", "codex")),
            agents=raw.get("agents", []),
        )
    except (TypeError, OverflowError) as error:
        raise ValueError(f"设置文件包含无效数值：{error}") from error
    validate_settings(settings)
    return settings, revision


def validate_settings(settings: AppSettings) -> None:
    if type(settings.schema_version) is not int or settings.schema_version != SCHEMA_VERSION:
        raise ValueError('不支持的设置版本，请保留原文件并使用匹配版本的应用')
    if type(settings.stage_timeout_seconds) is not int or type(settings.total_timeout_seconds) is not int:
        raise ValueError('超时必须为整数秒')
    if type(settings.output_multiplier) not in (int, float):
        raise ValueError('输出倍率必须为数值，不能是布尔值')
    validate_agents(settings.agents)
    validate_reasoning_effort(settings.codex_reasoning_effort)
    validate_reasoning_effort(settings.dsh_reasoning_effort, "dsh")
    validate_reasoning_effort(settings.claude_reasoning_effort, "claude")
    if type(settings.enable_dsh) is not bool or type(settings.enable_claude) is not bool:
        raise ValueError("DSH 和 Claude 启用开关必须为布尔值 true 或 false")
    if settings.default_mode not in {"quick", "standard", "deep"}:
        raise ValueError("默认模式无效")
    if not 60 <= settings.stage_timeout_seconds <= 3600:
        raise ValueError("单阶段超时必须在 60–3600 秒之间")
    if not 120 <= settings.total_timeout_seconds <= 14_400:
        raise ValueError("总超时必须在 120–14400 秒之间")
    if settings.total_timeout_seconds < settings.stage_timeout_seconds:
        raise ValueError("总超时不能短于单阶段超时")
    if not 0.5 <= settings.output_multiplier <= 2.0:
        raise ValueError("输出倍率必须在 0.5–2.0 之间")
    if settings.codex_entry not in {"astra", "sol"}:
        raise ValueError("Codex 入口必须为 Astra 或 Sol")
    for label, provider in (
        ("初案", settings.architect_provider),
        ("批评", settings.critic_provider),
        ("复核", settings.reviewer_provider),
        ("综合", settings.synthesizer_provider),
    ):
        if provider not in PROVIDERS and provider not in {agent['id'] for agent in settings.agents}:
            raise ValueError(f"{label}阶段的 AI 选择无效")
    validate_role_agents(settings.agents, {
        'architect': settings.architect_provider, 'critic': settings.critic_provider,
        'reviewer': settings.reviewer_provider, 'synthesizer': settings.synthesizer_provider,
    })


def validate_agents(agents: list[dict]) -> None:
    from .custom_agents import validate_agent
    if not isinstance(agents, list):
        raise ValueError('Agent 配置必须为列表')
    identifiers = set()
    for agent in agents:
        validate_agent(agent)
        if agent['id'] in identifiers:
            raise ValueError('Agent ID 重复')
        identifiers.add(agent['id'])


def validate_role_agents(agents: list[dict], roles: dict[str, str], *, execution: bool = False) -> None:
    from .custom_agents import validate_agent
    configured = {agent['id']: agent for agent in agents}
    for role, provider in roles.items():
        if provider in PROVIDERS:
            continue
        agent = configured.get(provider)
        if agent is None:
            raise ValueError(f'{role} 的 Agent 已删除或不存在，请重新选择')
        if not agent.get('enabled', True):
            raise ValueError(f'{role} 的 Agent 已停用，请重新选择')
        if agent['kind'] == 'cli' and role != 'architect':
            raise ValueError('通用 CLI 无法验证禁工具能力，仅能担任初案；批评、复核和综合请使用 API 或原生入口')
        if execution:
            validate_agent(agent, execution=True)


def save_settings(
    settings: AppSettings,
    *,
    expected_revision: int | None,
    path: Path | None = None,
    source: str = 'settings',
) -> int:
    validate_settings(settings)
    if source not in ('settings', 'history_restore'):
        raise ValueError('无效的配置修改来源')
    path = path or settings_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    lock = path.with_suffix(path.suffix + ".lock")
    from .execution_state import CONFLICT_ERRNOS, file_lock
    try:
        with file_lock(lock):
            current_revision = _revision(path)
            if current_revision != expected_revision:
                raise SettingsConflictError("设置已被另一个窗口修改，请重新打开设置")
            existing: dict = {}
            if path.is_file():
                try:
                    parsed = json.loads(path.read_text(encoding="utf-8"))
                    if isinstance(parsed, dict):
                        version = parsed.get('schema_version', parsed.get('schemaVersion', SCHEMA_VERSION))
                        if type(version) is bool or version not in (SCHEMA_VERSION, str(SCHEMA_VERSION)):
                            raise ValueError('现有设置版本不受支持，拒绝降级覆盖，请保留原文件')
                        existing = parsed
                except (UnicodeError, json.JSONDecodeError, RecursionError):
                    pass
            existing.pop("codex_model", None)
            from .agent_config_history import updated_history, HISTORY_KEY
            history = updated_history(existing, asdict(settings), source)
            existing.update(asdict(settings))
            existing[HISTORY_KEY] = history
            temporary = path.with_name(f".{path.name}.tmp-{uuid.uuid4().hex}")
            try:
                temporary.write_text(json.dumps(existing, ensure_ascii=False, indent=2), encoding="utf-8")
                _replace_file(temporary, path)
            finally:
                cleanup_temporary(temporary)
            revision = _revision(path)
            if revision is None:
                raise OSError("设置保存后无法读取")
            return revision
    except OSError as error:
        if error.errno in CONFLICT_ERRNOS:
            raise SettingsConflictError("设置正被另一个 AI委员会窗口修改") from error
        raise
