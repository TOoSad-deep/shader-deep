"""从环境变量读取模型配置并创建客户端."""

from __future__ import annotations

import os
from typing import TYPE_CHECKING

from langchain_openai import ChatOpenAI

from shader_deep.infrastructure.llm.budget import BudgetChatOpenAI, budget_active, workflow_default_output_limit
from shader_deep.infrastructure.llm.openrouter import OpenRouterChatOpenAI, is_openrouter

if TYPE_CHECKING:
    from langchain_core.language_models import BaseChatModel

GLM_WORKFLOW_REQUEST_OUTPUT = 65_536
GLM_FLASH_MODELS = frozenset({"z-ai/glm-5.3-flash", "glm-5.3-flash"})


def require_env(name: str) -> str:
    """读取一个必填且不能为空的环境变量.

    Args:
        name: 要读取的环境变量名称.

    Returns:
        去除首尾空白的配置值.

    Raises:
        ValueError: 环境变量未设置或内容为空白.
    """
    value = os.getenv(name, "").strip()
    if not value:
        msg = f"Missing required environment variable: {name}"
        raise ValueError(msg)
    return value


def _configuration_prefix() -> str:
    """按优先级整组选用配置, 不跨组补齐凭据."""
    # 任一字段非空就选中该组, 随后由 require_env 检查完整性.
    # 配了一半时直接报错, 避免地址属于一组、密钥却借用另一组.
    for prefix in ("OPENROUTER", "DS_MICU"):
        if any(os.getenv(f"{prefix}_{field}", "").strip() for field in ("MODEL", "BASE_URL", "API_KEY")):
            return prefix
    return "MICU"


def model_configuration_status() -> dict[str, str | bool]:
    """返回工作台可显示的模型名和配置完整性.

    Returns:
        当前组、模型名和必填项是否齐全. 不读取网络, 不返回凭据或服务地址.
    """
    group = _configuration_prefix()
    model = os.getenv(f"{group}_MODEL", "").strip()
    ready = all(os.getenv(f"{group}_{field}", "").strip() for field in ("MODEL", "BASE_URL", "API_KEY"))
    return {"group": group, "model": model, "ready": ready}


def configured_output_default(fallback: int) -> int:
    """返回本应用已核实的模型单次输出默认值, 其余模型使用调用方给定的预算."""
    model = os.getenv(f"{_configuration_prefix()}_MODEL", "").strip()
    return 131_072 if model in GLM_FLASH_MODELS else fallback


def workflow_role_output_limit(
    default: int, model: BaseChatModel | None, *, workflow_output_total: int | None = None, explicit_role_limit: bool = False
) -> int:
    """为工作流构造观察/评审默认配置, 缩小一次传输失败可占用的输出额度.

    Args:
        default: 独立角色已解析的默认单次上限.
        model: 工作流注入的模型, 省略时按当前有效配置组选择.
        workflow_output_total: 原始工作流输出总额, 省略时沿用在途阶段账本配置.
        explicit_role_limit: 角色上限是否来自调用方显式配置.

    Returns:
        显式客户配置的上限或工作流默认上限; 全局账本在发送时再按余额裁剪.
    """
    if isinstance(model, ChatOpenAI):
        limits = [model.max_tokens]
        for fields in (model.extra_body or {}, model.model_kwargs):
            limits.extend(fields.get(key) for key in ("max_tokens", "max_completion_tokens"))
        explicit = [value for value in limits if type(value) is int and value > 0]
        if explicit:
            return min(*explicit, default) if explicit_role_limit else min(explicit)
        name = model.model_name
    elif model is None:
        name = os.getenv(f"{_configuration_prefix()}_MODEL", "").strip()
    else:
        name = ""
    if explicit_role_limit:
        return default
    role_default = min(default, GLM_WORKFLOW_REQUEST_OUTPUT) if name in GLM_FLASH_MODELS else default
    return workflow_default_output_limit(role_default, workflow_output_total=workflow_output_total)


def _openrouter_body(model: str) -> dict[str, object]:
    """传递推理与选路设置, 优先使用显式配置."""
    provider: dict[str, object] = {"require_parameters": True}
    sorting = os.getenv("OPENROUTER_PROVIDER_SORT", "").strip()
    if sorting:
        if sorting not in {"price", "throughput", "latency"}:
            msg = "Invalid OPENROUTER_PROVIDER_SORT"
            raise ValueError(msg)
        provider["sort"] = sorting
    body: dict[str, object] = {"provider": provider}
    effort = os.getenv("OPENROUTER_REASONING_EFFORT", "").strip()
    if not effort and model in GLM_FLASH_MODELS:
        # 网关缺省为 max; 工具调用与推理共用单次输出额度.
        effort = "low"
    if effort:
        if effort not in {"max", "xhigh", "high", "medium", "low", "minimal", "none"}:
            msg = "Invalid OPENROUTER_REASONING_EFFORT"
            raise ValueError(msg)
        body["reasoning"] = {"effort": effort}
    return body


def build_model() -> ChatOpenAI:
    """依次选择 OpenRouter、DeepSeek 专用或 MICU 整组聊天配置.

    Returns:
        使用现有 Chat Completions 配置的聊天客户端.

    Raises:
        ValueError: 所选配置组的模型、地址或密钥缺失, 不会从另一组补齐.
    """
    # 这里只创建客户端; 真正的网络请求由 Agent 调用模型时发起.
    # 应用读取进程环境变量, .env 的加载由启动命令承担.
    prefix = _configuration_prefix()
    # 显式沿用 Chat Completions 协议, 与当前中转接口及工具调用测试保持一致.
    budgeted = budget_active()
    model = require_env(f"{prefix}_MODEL")
    base_url = require_env(f"{prefix}_BASE_URL")
    client = OpenRouterChatOpenAI if is_openrouter(base_url) else ChatOpenAI
    if budgeted:
        client = BudgetChatOpenAI
    return client(
        max_retries=0 if budgeted else None,
        model=model,
        base_url=base_url,
        api_key=require_env(f"{prefix}_API_KEY"),
        use_responses_api=False,
        # OpenRouter 只路由到支持实际请求参数的提供方, 防止静默忽略工具配置.
        extra_body=_openrouter_body(model) if prefix == "OPENROUTER" else None,
    )
