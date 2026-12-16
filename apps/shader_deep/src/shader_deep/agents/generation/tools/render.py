"""渲染候选、保存代码与 PNG, 将成功或失败结果登记到黑板."""

# 本文件中的函数没有直接注册为模型 Tool; session.render_shader 负责包装和调度.
# 一次尝试分为三步: 保存源码 -> 调用真实渲染器 -> 将结果写回黑板并落盘.

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

from shader_deep.agents.generation.tools.verification import verify_render
from shader_deep.domain.blackboard import add_candidate, add_result
from shader_deep.domain.local_probe import validate_patch_fragment
from shader_deep.domain.shader_parameters import bake_uniforms, resolve_uniforms
from shader_deep.domain.tasks import CandidateRecord, ResultRecord
from shader_deep.imaging.generation_comparison import compare_frames, comparison_frame
from shader_deep.infrastructure.storage.parameterized_candidate import CandidateParameters
from shader_deep.rendering import RenderError, WebGL2Renderer

if TYPE_CHECKING:
    from pathlib import Path

    from shader_deep.agents.generation.tools.session import RenderSession
    from shader_deep.domain.local_probe import LocalProbeBinding
    from shader_deep.domain.shader_parameters import ParameterSpec, UniformValue

CompileFingerprint = tuple[str, int, int, float, tuple[tuple[str, tuple[float, ...]], ...]]
_SOURCE_ERROR = re.compile(r"^\s*ERROR:\s*0:(\d{1,8}):\s*([^\x00\r\n]+)", re.MULTILINE)
_OPERANDS = re.compile(r"left-hand operand of type '([^']+)' and a right operand of type '([^']+)'")
_TRANSIENT = re.compile(r"out[ _-]of[ _-]memory|context[ _-](?:(?:is|was)[ _-])?lost|could not allocate", re.IGNORECASE)
_LINE_DIRECTIVE = re.compile(r"^\s*#\s*line\b", re.MULTILINE)
_MAX_DIAGNOSTICS = 4
_MAX_LINE_LENGTH = 320


@dataclass(frozen=True, kw_only=True)
class FailedCompilation:
    """同一会话中已登记的确定性失败及其原响应."""

    candidate_id: str
    response: str


def _bind_code(glsl: str, probe: LocalProbeBinding | None) -> str:
    if probe is None or probe.baseline_glsl is None or probe.patch_source is None:
        return glsl
    validate_patch_fragment(probe.patch_source)
    validate_patch_fragment(glsl)
    return probe.baseline_glsl.replace(probe.patch_source, glsl, 1)


def render_candidate(session: RenderSession, glsl_code: str, specs: tuple[ParameterSpec, ...] = (), *, rewrite_reason: str | None = None) -> str:
    """在会话的渲染线程中执行候选尝试并登记结果.

    Args:
        session: 持有预算、黑板和浏览器的当前会话.
        glsl_code: 待编译与渲染的完整 mainImage 代码.
        specs: 可选的外置参数声明, 首次渲染采用声明默认值.
        rewrite_reason: 继承历史基线后需要重写整稿的具体原因.

    Returns:
        JSON 格式的候选状态、预览路径或错误和剩余预算.
    """
    if (rejection := session.finished_receipt()) is not None:
        return rejection
    if session.scoped_choices and session.attempts < session.options.max_attempts:
        # 有资格的新稿尚未进入请求时先回看, 违规首稿则不占据基线位置.
        editable = session.modifiable_candidates(session.successful)
        if editable and not session.needs_declaration:
            return json.dumps({"status": "use_scoped_edit", "message": "请先回看已有可用稿, 再用 patch_shader 或 optimize_uniforms 定向修改."})
        if session.revision is not None and (not rewrite_reason or not rewrite_reason.strip()):
            return json.dumps({"status": "rewrite_reason_required", "message": "请填写整稿重写原因 rewrite_reason."})
    if specs and not session.options.optimize_parameters:
        return json.dumps({"status": "invalid_parameters", "message": "本轮未启用外置参数"})
    try:
        glsl_code = _bind_code(glsl_code, session.local_probe)
    except ValueError as exc:
        return _invalid_source(session, glsl_code, str(exc))
    return _render_attempt(session, glsl_code, specs, rewrite_reason=rewrite_reason)


def _fingerprint(session: RenderSession, code: str, uniforms: dict[str, UniformValue]) -> CompileFingerprint:
    options = session.options
    values = tuple((name, value if isinstance(value, tuple) else (value,)) for name, value in sorted(uniforms.items()))
    return hashlib.sha256(code.encode("utf-8")).hexdigest(), options.width, options.height, options.time, values


def _compiler_diagnostics(error: RenderError, code: str) -> list[dict[str, object]]:
    # 编译阶段也会报告显存或上下文故障. 只有定位到当前源码的驱动错误可以复用.
    if error.stage != "fragment_compile" or _TRANSIENT.search(error.log) or _LINE_DIRECTIVE.search(code):
        return []
    lines = code.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    evidence: list[dict[str, object]] = []
    for match in _SOURCE_ERROR.finditer(error.log):
        line, message = int(match[1]), match[2]
        if not 0 < line <= len(lines):
            continue
        item: dict[str, object] = {"line": line, "source": lines[line - 1][:_MAX_LINE_LENGTH], "message": message[:_MAX_LINE_LENGTH]}
        if (operands := _OPERANDS.search(message)) is not None:
            item["operand_types"] = {"left": operands[1], "right": operands[2]}
        evidence.append(item)
        if len(evidence) >= _MAX_DIAGNOSTICS:
            break
    return evidence


def _replay_failure(session: RenderSession, cached: FailedCompilation) -> str:
    session.note_compile_replay(cached.candidate_id)
    receipt = json.loads(cached.response)
    receipt.update(
        reused_compile_failure=True,
        attempts_remaining=session.options.max_attempts - session.attempts,
        message="这份有效源码已在同一条件下编译失败。请修正诊断指出的表达式后再提交。",
    )
    session.save()
    return json.dumps(receipt, ensure_ascii=False)


def _save_code(session: RenderSession, candidate_id: str, code_path: Path, glsl_code: str) -> None:
    code_path.write_text(glsl_code, encoding="utf-8")
    if session.memory is not None:
        session.memory.register_code(candidate_id, code_path, operation="patch_shader" if candidate_id in session.patch_history else "render_shader")


def _invalid_source(
    session: RenderSession, code: str, error: str, provenance: dict[str, object] | None = None, *, rewrite_reason: str | None = None
) -> str:
    if (rejection := session.begin_attempt()) is not None:
        return rejection
    identity, preview = candidate_paths(session)
    path = preview.with_suffix(".glsl")
    if provenance is not None:
        session.patch_history[identity] = provenance
    if rewrite_reason:
        session.rewrite_reasons[identity] = rewrite_reason.strip()
    _save_code(session, identity, path, code)
    return record_candidate(session, identity, path, None, error)


def _render_attempt(
    session: RenderSession,
    glsl_code: str,
    specs: tuple[ParameterSpec, ...],
    uniforms: dict[str, UniformValue] | None = None,
    *,
    provenance: dict[str, object] | None = None,
    rewrite_reason: str | None = None,
) -> str:
    try:
        uniforms = resolve_uniforms(specs, uniforms)
        if specs or session.options.optimize_parameters:
            bake_uniforms(glsl_code, specs, uniforms)
    except ValueError as exc:
        return _invalid_source(session, glsl_code, str(exc), provenance, rewrite_reason=rewrite_reason)
    fingerprint = _fingerprint(session, glsl_code, uniforms)
    if (failed := session.compile_failures.get(fingerprint)) is not None:
        return _replay_failure(session, failed)
    if (rejection := session.begin_attempt()) is not None:
        return rejection
    candidate_id, preview = candidate_paths(session)
    code_path = preview.with_suffix(".glsl")
    if provenance is not None:
        session.patch_history[candidate_id] = provenance
    if rewrite_reason:
        session.rewrite_reasons[candidate_id] = rewrite_reason.strip()
    _save_code(session, candidate_id, code_path, glsl_code)
    params = CandidateParameters(specs=specs, uniforms=uniforms) if specs else None
    try:
        _render_png(session, glsl_code, preview, params)
    except (RenderError, ValueError) as exc:
        return _renderer_failure(session, candidate_id, code_path, glsl_code, fingerprint, exc)
    return record_candidate(
        session, candidate_id, code_path, preview, None, params=params, parent_id=str(provenance["baseline_id"]) if provenance else None
    )


def _renderer_failure(
    session: RenderSession, candidate_id: str, path: Path, code: str, fingerprint: CompileFingerprint, error: RenderError | ValueError
) -> str:
    evidence = _compiler_diagnostics(error, code) if isinstance(error, RenderError) else []
    if not evidence:
        return record_candidate(session, candidate_id, path, None, str(error))
    compile_failure: dict[str, object] = {"stage": "fragment_compile", "source_sha256": fingerprint[0], "diagnostics": evidence}
    session.compile_diagnostics[candidate_id] = compile_failure
    response = record_candidate(
        session,
        candidate_id,
        path,
        None,
        str(error),
        extra={"code_path": str(path), "compile_failure": compile_failure},
    )
    session.compile_failures[fingerprint] = FailedCompilation(candidate_id=candidate_id, response=response)
    return response


def current_renderer(session: RenderSession) -> WebGL2Renderer:
    """在串行线程内按需启动浏览器, 由生成会话统一关闭."""
    if session.renderer is None:
        renderer = WebGL2Renderer()
        renderer.__enter__()
        session.renderer = renderer
    return session.renderer


def _render_png(session: RenderSession, glsl_code: str, preview: Path, params: CandidateParameters | None = None) -> None:
    renderer = current_renderer(session)
    args = (glsl_code, session.options.width, session.options.height, session.options.time)
    preview.write_bytes(renderer.render(*args) if params is None else renderer.render(*args, uniforms=params.uniforms))


def candidate_paths(session: RenderSession) -> tuple[str, Path]:
    """以本次尝试编号生成候选 ID 与预览路径."""
    return f"{session.run_dir.name}-c{session.attempts:03d}", session.run_dir / f"candidate-{session.attempts:03d}.png"


def record_candidate(
    session: RenderSession,
    candidate_id: str,
    code: Path,
    preview: Path | None,
    error: str | None,
    *,
    params: CandidateParameters | None = None,
    extra: dict[str, object] | None = None,
    parent_id: str | None = None,
) -> str:
    """登记已落盘或失败的候选, 由上下文负责呈现成功预览."""
    parameter_path = None
    if preview is not None and params is not None:
        parameter_path = preview.with_suffix(".parameters.json")
        params.save(parameter_path, code, preview, time=session.options.time)
    # CandidateRecord 记录产物及来源; ResultRecord 记录本次尝试发生了什么.
    # 两条记录都保留失败尝试, 便于后续上下文展示错误和用户追溯.
    candidate = CandidateRecord(
        id=candidate_id,
        task_id=session.task_id,
        code_path=str(code),
        preview_path=str(preview) if preview is not None else None,
        limitations=(error,) if error is not None else (),
        render_record_path=str(parameter_path) if parameter_path is not None else None,
    )
    # add_* 返回新黑板, 必须重新赋值; 先登记候选, 后登记引用该候选的结果.
    session.state = add_candidate(session.state, candidate)
    session.state = add_result(
        session.state,
        ResultRecord(
            id=f"{candidate_id}-render",
            task_id=session.task_id,
            # 渲染成功还没有完成视觉自检, 因而此处的业务提交仍为 partial.
            status="partial",
            candidate_ids=(candidate_id,),
            summary="真实 WebGL2 渲染成功, 等待对照参考检查" if error is None else "候选编译或渲染失败",
            limitations=(error,) if error is not None else (),
        ),
    )
    verification = {}
    if preview is not None:
        session.successful.add(candidate_id)
        verification = verify_render(session, candidate, parent_id)
        if (
            (reference := session.comparison_reference) is not None
            and (frame := comparison_frame(preview.read_bytes())) is not None
            and (comparison := compare_frames(reference, frame))
        ):
            session.pixel_comparisons[candidate_id] = comparison
    session.save()
    materials = session.memory.record_render(candidate_id, code, preview, error, parameter_path=parameter_path) if session.memory is not None else {}
    # 工具反馈是简短 JSON 字符串; 图片本体由下一轮 Context 读取, 不在这里内联.
    # 此处 status 描述渲染动作, 与 ResultRecord.status 的任务提交状态含义不同.
    return json.dumps(
        {
            "status": "rendered" if error is None else "render_error",
            "candidate_id": candidate_id,
            "preview_path": candidate.preview_path,
            "error": error,
            "attempts_remaining": session.options.max_attempts - session.attempts,
            **(extra or {}),
            **verification,
            **materials,
        },
        ensure_ascii=False,
    )
