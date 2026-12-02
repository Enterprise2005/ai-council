from __future__ import annotations

import json
import hashlib
import math
import os
import uuid
from datetime import datetime
from dataclasses import dataclass
from pathlib import Path


VALID_MODES = {"quick", "standard", "deep", "consultation", "automatic"}


def display_history_time(value: str) -> str:
    """Display offset-aware timestamps in the computer's local timezone."""
    try:
        parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
        if parsed.tzinfo is not None:
            parsed = parsed.astimezone()
        return parsed.strftime('%Y-%m-%d %H:%M:%S')
    except ValueError:
        return value.replace('T', ' ')[:19]


@dataclass(slots=True)
class HistoryEntry:
    run_directory: Path
    version: int
    created_at: str
    project: str
    status: str
    mode: str
    mode_inferred: bool
    duration_seconds: float | None
    tokens: int | None
    models: str
    source: str = "desktop"
    execution_mode: str = "unknown"
    machine_verified: bool = False
    automatic_success: bool = False
    wall_duration_seconds: float | None = None


def _usage_tokens(usage: object) -> int | None:
    if not isinstance(usage, dict):
        return None
    for key in ("totalTokens", "total_tokens"):
        value = usage.get(key)
        if type(value) is int and value >= 0:
            return value
    input_tokens = usage.get("input_tokens")
    output_tokens = usage.get("output_tokens")
    if type(input_tokens) is int and input_tokens >= 0 and type(output_tokens) is int and output_tokens >= 0:
        return input_tokens + output_tokens
    return None


def _stage_totals(stages: object) -> tuple[float | None, int | None]:
    if not isinstance(stages, dict):
        return None, None
    duration = 0.0
    tokens = 0
    executed = 0
    duration_complete = True
    tokens_complete = True
    for stage in stages.values():
        if not isinstance(stage, dict) or stage.get("status") == "skipped":
            continue
        if "exitCode" not in stage:
            continue
        executed += 1
        seconds = stage.get("durationSeconds")
        try:
            valid_seconds = type(seconds) in (int, float) and seconds >= 0 and math.isfinite(seconds)
        except OverflowError as error:
            raise ValueError("历史耗时超出可表示范围，记录损坏") from error
        if valid_seconds:
            duration += float(seconds)
            if not math.isfinite(duration): duration_complete = False
        else:
            duration_complete = False
        stage_tokens = _usage_tokens(stage.get("usage"))
        if stage_tokens is None:
            tokens_complete = False
        else:
            tokens += stage_tokens
    if executed == 0:
        return None, None
    return (
        duration if duration_complete else None,
        tokens if tokens_complete else None,
    )


def _run_stages(directory: Path, manifest: dict) -> dict:
    """Prefer per-call receipts; recover recorded costs from older artifacts."""
    stages = {}
    seen = set()
    review_records = set()
    task_artifacts = set()

    def read(path):
        try:
            value = json.loads(path.read_text(encoding='utf-8'))
            return value if isinstance(value, dict) else {}
        except (OSError, ValueError, RecursionError):
            return {}

    def add(stage, identity, *, review=False):
        if not isinstance(stage, dict) or stage.get('aggregate') or stage.get('provider') == 'Codex workers':
            return
        batches = stage.get('batches')
        if isinstance(batches, list):
            for index, batch in enumerate(batches):
                if isinstance(batch, dict):
                    add(batch.get('originalStage'), f'{identity}:{index}', review=True)
            return
        if 'exitCode' not in stage:
            return
        key = stage.get('callId') or identity
        if key not in seen:
            stages[str(key)] = stage
            seen.add(key)
        if review:
            review_records.add(json.dumps(stage, sort_keys=True))

    for path in sorted((directory / 'model-calls').glob('*.json')):
        add(read(path), str(path))
    for section in ('stages', 'executionStages', 'modificationStages'):
        values = manifest.get(section)
        if isinstance(values, dict):
            for name, stage in values.items():
                add(stage, f'{section}:{name}')
    for path in [*sorted((directory / 'execution-attempts').glob('*/tasks.json')),
                 directory / 'parallel-tasks.json']:
        tasks = read(path).get('tasks', {})
        if isinstance(tasks, dict):
            for name, stage in tasks.items():
                if isinstance(stage, dict):
                    artifact = stage.get('patchArtifact')
                    if artifact is not None and not isinstance(artifact, str):
                        raise ValueError('历史补丁产物路径类型无效')
                    if artifact and artifact in task_artifacts:
                        continue
                    if artifact:
                        task_artifacts.add(artifact)
                    identity = hashlib.sha256(artifact.encode('utf-8')).hexdigest() if artifact else f'{path}:{name}'
                    add(stage, identity)
    for path in sorted((directory / 'review-cache').glob('*.json')):
        stage = read(path).get('stage')
        if isinstance(stage, dict) and json.dumps(stage, sort_keys=True) not in review_records:
            add(stage, str(path))
    return stages


EXECUTION_MODE_LABELS = {
    "automatic": "自动流程",
    "assisted": "人工协助",
    "unknown": "来源未确认",
}


def _execution_mode_label(mode: str) -> str:
    return EXECUTION_MODE_LABELS.get(mode, EXECUTION_MODE_LABELS["unknown"])


def _resolve_provenance(directory: Path, manifest: dict) -> tuple[str, bool, bool]:
    from .execution_state import _read_guard_state

    marker = _read_guard_state(directory) or {}
    if not isinstance(marker, dict):
        marker = {}
    manifest_mode = manifest.get("executionMode")
    machine_verified = manifest.get("machineVerified") is True
    marker_state = marker.get("state")
    marker_origin = marker.get("origin")
    if manifest_mode == "assisted" or marker_origin == "assisted":
        return "assisted", machine_verified, False
    mode = "unknown"
    automatic_success = False
    if (
        manifest_mode == "automatic"
        and marker_state == "managed"
        and marker_origin == "automatic"
    ):
        mode = "automatic"
        automatic_success = machine_verified and manifest.get("automaticSuccess") is True
    return mode, machine_verified, automatic_success
def display_history_status(entry: HistoryEntry) -> str:
    """Display-only label; entry.status itself is never mutated for resume logic."""
    if entry.status not in {"implemented", "modified"}:
        return entry.status
    if entry.execution_mode == "assisted":
        return f"{entry.status}（人工协助）"
    if entry.execution_mode != "automatic":
        return f"{entry.status}（来源未确认）"
    return entry.status


def load_history(runs_root: Path, *, limit: int = 1000) -> tuple[list[HistoryEntry], int]:
    if not runs_root.is_dir():
        return [], 0
    candidates = []
    invalid = 0
    for directory in runs_root.iterdir():
        if not directory.is_dir():
            continue
        try:
            manifest = json.loads((directory / 'manifest.json').read_text(encoding='utf-8'))
            if not isinstance(manifest, dict):
                raise ValueError('manifest must be an object')
            try:
                created = datetime.fromisoformat(manifest.get('createdAt', '').replace('Z', '+00:00')).timestamp()
            except (AttributeError, ValueError, TypeError, OverflowError, OSError):
                try:
                    created = datetime.strptime(directory.name[:15], '%Y%m%d-%H%M%S').timestamp()
                except (ValueError, OverflowError, OSError):
                    created = 0
            candidates.append((created, directory.name, directory, manifest))
        except (OSError, ValueError, TypeError, RecursionError):
            invalid += 1
    entries: list[HistoryEntry] = []
    for _, _, directory, manifest in sorted(candidates, reverse=True):
        if len(entries) >= max(0, limit):
            break
        try:
            version = int(manifest.get("version", 1))
            raw_mode = manifest.get("mode")
            if raw_mode in VALID_MODES:
                mode = str(raw_mode)
                inferred = False
            else:
                mode = "standard" if version >= 2 else "legacy"
                inferred = True
            from .execution_state import execution_status
            if manifest.get('source') == 'mcp' and manifest.get('tool') == 'start_dsh':
                from .council_jobs import inspect_state
                manifest, _ = inspect_state(directory)
                status = str(manifest.get('status', 'unknown'))
            else:
                status = execution_status(directory, str(manifest.get("status", "unknown")))
            execution_mode, machine_verified, automatic_success = _resolve_provenance(directory, manifest)
            stages = _run_stages(directory, manifest)
            duration, tokens = _stage_totals(stages)
            reported_models: list[str] = []
            if isinstance(stages, dict):
                for stage in stages.values():
                    if not isinstance(stage, dict):
                        continue
                    snapshot = stage.get('agentSnapshot')
                    if isinstance(snapshot, dict):
                        value = (f"{snapshot.get('name', stage.get('provider', 'Agent'))} [{snapshot.get('id', '?')}]"
                                 f" 请求：{stage.get('requestedModel') or '未知'}；报告：{stage.get('model') or '未报告'}")
                        if value not in reported_models:
                            reported_models.append(value)
                        continue
                    if not stage.get('model'):
                        continue
                    label = str(stage.get("provider") or "模型")
                    value = f"{label}: {stage['model']}"
                    if value not in reported_models:
                        reported_models.append(value)
            entries.append(
                HistoryEntry(
                    run_directory=directory,
                    version=version,
                    source=str(manifest.get("source", "desktop")),
                    created_at=str(manifest.get("createdAt", "")),
                    project=str(manifest.get("project", "")),
                    status=status,
                    mode=mode,
                    mode_inferred=inferred,
                    duration_seconds=duration,
                    wall_duration_seconds=(manifest['wallDurationSeconds'] if type(manifest.get('wallDurationSeconds')) in (int,float)
                                           and 0 <= manifest['wallDurationSeconds'] <= 1_000_000_000 else None),
                    tokens=tokens,
                    models="；".join(reported_models) if reported_models else "未报告",
                    execution_mode=execution_mode,
                    machine_verified=machine_verified,
                    automatic_success=automatic_success,
                )
            )
        except (OSError, ValueError, TypeError, KeyError, OverflowError, json.JSONDecodeError, RecursionError):
            invalid += 1
    return entries, invalid


def load_run_artifacts(entry: HistoryEntry) -> dict[str, str]:
    def read(name: str, fallback: str = "") -> str:
        try:
            return (entry.run_directory / name).read_text(encoding="utf-8")
        except UnicodeError:
            return f"{name} 编码损坏，无法读取（需要 UTF-8）。"
        except OSError:
            return fallback

    if entry.source == "mcp":
        return {
            "goal": read("goal.md"), "initial": read("context.md"),
            "critique": "本次为 AI 调用的单次 DSH 咨询。",
            "claude": "本次未调用 Claude。", "final": read("answer.md", "咨询结果尚未保存。"),
            "execution": "本次咨询不执行项目修改。",
        }
    if entry.version <= 1:
        claude = "此旧版记录没有 Claude 复核阶段。"
        final_name = "03-codex-final.md"
    else:
        claude = read("03-claude-review.md", "Claude 复核记录缺失。")
        final_name = "04-codex-final.md"
    return {
        "goal": read("goal.md"),
        "initial": read("01-codex-initial.md", "Codex 初案记录缺失。"),
        "critique": read("02-dsh-critique.md", "DSH 批评记录缺失。"),
        "claude": claude,
        "final": read(final_name, "Codex 综合记录缺失。"),
        "execution": read("09-execution-final.md", read("09-modification-final.md",read('integration-check.md','执行尚未完成，请查看检查点与尝试记录。'))),
        "tasks": read('parallel-tasks.json'),
        "checkpoint": read('execution-checkpoint.json'),
        "preflight": read('execution-preflight.json'),
    }


def render_run_markdown(entry: HistoryEntry, artifacts: dict[str, str]) -> str:
    mode_note = "（推断）" if entry.mode_inferred else ""
    duration = "N/A" if entry.duration_seconds is None else f"{entry.duration_seconds:.1f} 秒"
    tokens = "N/A" if entry.tokens is None else f"{entry.tokens:,}"
    if entry.source == "mcp":
        return "\n".join([
            "# AI 调用 · DSH 咨询报告", "", f"- 创建时间：{entry.created_at or '未知'}",
            f"- 项目：{entry.project or '调用方未提供'}", f"- 状态：{entry.status}",
            f"- 模型累计耗时：{duration}", f"- Token：{tokens}", f"- 模型：{entry.models}",
            "", "## 调用问题", "", artifacts.get("goal", ""),
            "", "## 提供的上下文", "", artifacts.get("initial", ""),
            "", "## 咨询结果", "", artifacts.get("final", ""), "",
        ])
    sections = [
        "# AI委员会讨论报告",
        "",
        f"- 创建时间：{entry.created_at or '未知'}",
        f"- 项目：{entry.project or '未知'}",
        f"- 状态：{entry.status}",
        f"- 模式：{entry.mode}{mode_note}",
        f"- 执行来源：{_execution_mode_label(entry.execution_mode)}",
        f"- 机器核验：{'已通过' if entry.machine_verified else '未核验'}",
        f"- 自动流程成功：{'是' if entry.automatic_success else '否'}",
        f"- 模型累计耗时：{duration}",
        f"- 本次文本执行等待（不含规划）：{str(round(entry.wall_duration_seconds, 2)) + ' 秒' if entry.wall_duration_seconds is not None else 'N/A'}",
        f"- Token：{tokens}",
        f"- 模型：{entry.models}",
        "",
        "## 项目目标",
        "",
        artifacts.get("goal", ""),
        "",
        "## 1. 初案",
        "",
        artifacts.get("initial", ""),
        "",
        "## 2. 批评",
        "",
        artifacts.get("critique", ""),
        "",
        "## 3. 复核",
        "",
        artifacts.get("claude", ""),
        "",
        "## 4. 综合",
        "",
        artifacts.get("final", ""),
        "",
        "## 5. 创建与验收",
        "",
        artifacts.get("execution", "未执行项目创建。"),
        "", "## 6. 任务、检查点与预检", "",
        artifacts.get('tasks',''), "", artifacts.get('checkpoint',''), "", artifacts.get('preflight',''),
        "",
    ]
    return "\n".join(sections)


def export_run_markdown(entry: HistoryEntry, destination: Path) -> None:
    destination = destination.resolve()
    destination.parent.mkdir(parents=True, exist_ok=True)
    content = render_run_markdown(entry, load_run_artifacts(entry))
    temporary = destination.with_name(f".{destination.name}.tmp-{uuid.uuid4().hex}")
    try:
        temporary.write_text(content, encoding="utf-8")
        os.replace(temporary, destination)
    finally:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass
