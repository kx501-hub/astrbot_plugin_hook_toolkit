"""Hook Toolkit 入口，提供插件代理、子代理工具注入和插件显示名处理。"""

from __future__ import annotations

from importlib.util import find_spec
from typing import Any

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.provider import ProviderRequest
from astrbot.api.star import Context, Star

from .core.display_name import apply_display_names
from .core.network_proxy import PluginProxyManager


class HookToolkitPlugin(Star):
    """通过运行时补丁配置插件代理、子代理工具与插件显示名。"""

    def __init__(self, context: Context, config: AstrBotConfig) -> None:
        super().__init__(context)
        self.context = context
        self.config: AstrBotConfig = config
        self._proxy_manager = PluginProxyManager()
        self._uses_legacy_subagents = (
            find_spec("astrbot.core.astr_agent_tool_exec") is not None
        )

    async def initialize(self) -> None:
        """加载时规范化显示名、安装代理补丁并提示子代理配置迁移。"""
        if (
            not self._uses_legacy_subagents
            and self._feature_enabled("enable_subagent_tools")
            and self.config.get("subagent_tool_map")
        ):
            logger.info(
                "Hook Toolkit：当前 AstrBot 使用原生子代理，已跳过旧版工具映射。"
                "请在 AstrBot 的专用 Agent 人格中配置工具。"
            )
        self._fix_display_names("initialize")
        if self._feature_enabled("enable_plugin_proxy"):
            self._proxy_manager.install(self.config.get("plugin_proxy_rules", []))

    async def terminate(self) -> None:
        """卸载网络代理补丁并释放附加连接池。"""
        await self._proxy_manager.uninstall()

    @filter.on_plugin_loaded()
    async def on_plugin_loaded(self, metadata: Any) -> None:
        """在插件加载或重载完成后规范化显示名。

        Args:
            metadata: 本次加载完成的插件元数据。
        """
        self._fix_display_names("on_plugin_loaded")

    @filter.on_astrbot_loaded()
    async def on_astrbot_loaded(self) -> None:
        """启动完成后统一规范化插件显示名。"""
        self._fix_display_names("on_astrbot_loaded")
        self._proxy_manager.report_unmatched()

    @filter.on_llm_request()
    async def inject_subagent_builtin_tools(
        self,
        event: AstrMessageEvent,
        req: ProviderRequest,
    ) -> None:
        """在旧版 AstrBot 的模型请求中补充子代理内置工具。

        Args:
            event: 用于读取会话配置的当前消息事件。
            req: 包含旧版子代理委派工具的模型请求。
        """
        if not self._uses_legacy_subagents or not self._feature_enabled(
            "enable_subagent_tools"
        ):
            return

        from astrbot.core.agent.handoff import HandoffTool

        from .core.handoff_tools import inject_subagent_tools

        toolset = req.func_tool
        if not toolset:
            return

        handoffs = [
            tool
            for tool in (getattr(toolset, "tools", None) or [])
            if isinstance(tool, HandoffTool)
        ]
        if not handoffs:
            # SubAgent orchestration is not in use for this request.
            return

        # Only needed when a subagent used to inherit "all tools"; expanding that
        # into an explicit list would otherwise drop runtime computer tools.
        extra_tools = (
            self._runtime_computer_tools(event)
            if any(tool.agent.tools is None for tool in handoffs)
            else []
        )

        injected = inject_subagent_tools(
            tool_mgr=self.context.get_llm_tool_manager(),
            toolset=toolset,
            tool_map=self.config.get("subagent_tool_map"),
            extra_tools=extra_tools,
        )
        if injected:
            summary = "; ".join(
                f"{agent} <- {', '.join(names)}" for agent, names in injected.items()
            )
            logger.debug(f"Injected builtin tools into subagents: {summary}")

    def _runtime_computer_tools(self, event: AstrMessageEvent) -> list[Any]:
        """Resolve runtime computer-use tools that a subagent would inherit.

        Args:
            event: Current message event, used to read the session config.

        Returns:
            Runtime computer-use tool instances; empty when the runtime is disabled
            or when resolution fails.
        """
        from astrbot.core.astr_agent_tool_exec import FunctionToolExecutor

        try:
            config = self.context.get_config(umo=event.unified_msg_origin) or {}
            provider_settings = config.get("provider_settings") or {}
            runtime = str(provider_settings.get("computer_use_runtime", "none"))
            if runtime in {"", "none"}:
                return []
            booter = (provider_settings.get("sandbox") or {}).get("booter")
            tools = FunctionToolExecutor._get_runtime_computer_tools(
                runtime,
                self.context.get_llm_tool_manager(),
                booter,
            )
            return list(tools.values())
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"Failed to resolve runtime computer tools: {exc!s}")
            return []

    def _fix_display_names(self, source: str) -> None:
        """Normalize display names of plugins that do not provide one.

        Args:
            source: Hook that triggered the run, used for logging only.
        """
        if not self._feature_enabled("enable_display_name_fix"):
            return

        changed = apply_display_names(
            overrides=self.config.get("display_name_overrides"),
            skip=self._string_list("display_name_skip"),
            uppercase_words=self._string_list("display_name_uppercase_words"),
            include_reserved=bool(
                self.config.get("display_name_include_reserved", False)
            ),
        )
        if changed:
            summary = ", ".join(f"{name} -> {display}" for name, display in changed)
            logger.info(
                f"[{source}] normalized {len(changed)} plugin display name(s): {summary}"
            )

    def _feature_enabled(self, key: str) -> bool:
        """Return whether a feature switch is on.

        Disabling the plugin itself is the global switch, so only the feature
        switch is checked here.

        Args:
            key: Feature switch name in the plugin config.

        Returns:
            ``True`` when the feature switch is truthy (missing means enabled).
        """
        return bool(self.config.get(key, True))

    def _string_list(self, key: str) -> list[str]:
        """Read a plugin config value as a list of non-empty strings.

        Args:
            key: Config item name.

        Returns:
            Stripped string items; empty when the value is not a list.
        """
        raw = self.config.get(key)
        if not isinstance(raw, (list, tuple)):
            return []
        return [str(item).strip() for item in raw if str(item).strip()]
