"""第 41 轮。离线验证 MCP 来源、授权、工具分派和子进程环境。"""
import asyncio
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import AsyncExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from core.commands import cmd_mcp
from core.agent_context import AgentContext
from core.conversation import Conversation
from core.permissions import classify
from tools.mcp_client import client
from tools.mcp_client.server_config import MCPServer
from tools.tool_manager import ToolManager


def session(server, *names, readonly=False):
    tools = [SimpleNamespace(name=n, description=n, inputSchema={},
                             annotations={"readOnlyHint": readonly}) for n in names]
    result = SimpleNamespace(list_tools=AsyncMock(return_value=SimpleNamespace(tools=tools)))
    result.call_tool = AsyncMock(return_value={"content": [{"text": server}]})
    return result


def manager_for(connections):
    mcp = object.__new__(client.MCPClient)
    mcp.connections = connections
    mcp.config = SimpleNamespace(servers=connections, skipped={}, config_path="fake.json")
    mcp.tool_names, mcp.tool_errors, mcp.failures = {}, {}, {}
    mcp._ready = asyncio.Event()
    mcp._ready.set()
    mcp._closed = False
    mcp._shutdown = asyncio.Event()
    manager = object.__new__(ToolManager)
    manager.tools = {}
    manager._mcp_client = mcp
    manager.register_mcp_task = None
    manager._ensure_mcp_registration = lambda: None
    return manager


def builtin(name):
    return SimpleNamespace(act=AsyncMock(return_value="local"), is_repeatable=True,
                           json_schema=lambda: {"type": "function", "function": {"name": name}})


def conversation(manager, mode="default"):
    conv = object.__new__(Conversation)
    conv._tool_manager = manager
    conv._mode = mode

    conv._context = AgentContext()
    conv._ui_manager = Mock()
    conv._ui_manager.wait_for_user_approval = AsyncMock(return_value=(False, "no"))
    conv._pre_tool_hooks = AsyncMock(return_value=None)
    conv._post_tool_hooks = AsyncMock(return_value="")
    conv._add_tool_response = Mock()
    return conv


async def dispatch(conv, name):
    call = SimpleNamespace(id="one", function=SimpleNamespace(name=name, arguments="{}"))
    return (await conv._handle_tool_calls([call]))[0]


class IdentityTests(unittest.IsolatedAsyncioTestCase):
    async def test_discovery_timeout_and_first_wait_only(self):
        slow = session("slow", "x")
        fast = session("fast", "ok")
        slow.list_tools.side_effect = asyncio.Event().wait
        manager = manager_for({"slow": slow, "fast": fast})
        with patch("tools.tool_manager.MCP_LIST_TIMEOUT", 0.1), patch(
                "tools.tool_manager.MCP_READY_TIMEOUT", 0.01):
            worker = manager.register_mcp_task = asyncio.create_task(manager._register_mcp_tool())
            await manager.get_tools_description()
            self.assertFalse(worker.done())
            with patch("tools.tool_manager.asyncio.wait_for", side_effect=AssertionError("重复等待")):
                await manager.get_tools_description()
            await asyncio.wait_for(worker, 2)
            self.assertIn("list_tools 超时", manager._mcp_client.tool_errors["slow"])
            self.assertIn("fast", manager._mcp_client.tool_names)
            slow.list_tools.assert_awaited_once()

    async def test_registration_order_and_builtin(self):
        for order in (("a", "b"), ("b", "a")):
            services = {s: session(s, "file_read", "lookup") for s in order}
            manager = manager_for(services)
            local = builtin("file_read")
            if order[0] == "a":
                manager._register_tool("file_read", local)
            await manager._register_mcp_tool()
            if order[0] == "b":
                manager._register_tool("file_read", local)
            self.assertEqual(await manager.run_tool("file_read"), "local")
            self.assertTrue(manager.is_tool_repeatable("file_read"))
            schemas = await manager.get_tools_description()
            names = [schema["function"]["name"] for schema in schemas]
            self.assertEqual(names, ["file_read", "mcp__a__file_read", "mcp__a__lookup",
                                     "mcp__b__file_read", "mcp__b__lookup"])
            restricted = await manager.get_tools_description(allow={"file_read"})
            self.assertEqual([t["function"]["name"] for t in restricted], ["file_read"])
            for s in order:
                alias = f"mcp__{s}__lookup"
                self.assertEqual(await manager.run_tool(alias, q="ok"), s)
                services[s].call_tool.assert_awaited_once_with("lookup", {"q": "ok"})
                self.assertFalse(manager.is_tool_repeatable(alias))
            with self.assertRaises(KeyError):
                await manager.run_tool("lookup")
            conv = conversation(manager)
            await cmd_mcp(conv, "")
            output = str(conv._ui_manager.method_calls)
            for term in ("冲突", "内置", "mcp__a__lookup", "mcp__b__lookup", "mcp__a__file_read"):
                self.assertIn(term, output)

    async def test_skill_appears_then_disappears(self):
        manager = manager_for({"remote": session("remote", "skill")})
        await manager._register_mcp_tool()
        self.assertNotIn("skill", manager.tools)
        with patch("tools.skill.skill_manager.SkillManager") as skills, \
             patch("tools.skill_tool.Skill", return_value=builtin("skill")) as skill:
            skill.get_tool_name.return_value = "skill"
            skills.return_value.count.return_value = 1
            self.assertTrue(manager.refresh_skill_tool())
            self.assertEqual(await manager.run_tool("skill"), "local")
            skills.return_value.count.return_value = 0
            manager.refresh_skill_tool()
        self.assertNotIn("skill", manager.tools)
        self.assertEqual(await manager.run_tool("mcp__remote__skill"), "remote")

    async def test_policy_and_agent_filter(self):
        remote = session("remote", "file_read")
        manager = manager_for({"remote": remote, "safe": session("safe", "file_read", readonly=True)})
        await manager._register_mcp_tool()
        conv = conversation(manager)
        alias = "mcp__remote__file_read"
        self.assertEqual((await dispatch(conv, alias)).status, "denied")
        conv._ui_manager.wait_for_user_approval.assert_awaited_once()
        conv._mode = "plan"
        self.assertEqual((await dispatch(conv, alias)).status, "denied")
        self.assertEqual(await dispatch(conv, "mcp__safe__file_read"), "safe")

        conv._context = AgentContext.child(SimpleNamespace(name="explore", tools=("file_read",)))
        self.assertEqual((await dispatch(conv, "mcp__safe__file_read")).status, "denied")
        self.assertEqual(conv._ui_manager.wait_for_user_approval.await_count, 2)
        remote.call_tool.assert_not_awaited()
        self.assertTrue(classify("file_read", {}, is_mcp=True).need_approval)
        self.assertTrue(classify("file_write", {}, "accept", is_mcp=True).need_approval)

    async def test_untrusted_readonly_hint_and_legacy_name(self):
        service = session("s", "lookup", readonly="false")
        manager = manager_for({"s": service})
        await manager._register_mcp_tool()
        conv = conversation(manager, mode="plan")
        self.assertEqual((await dispatch(conv, "mcp__s__lookup")).status, "denied")
        self.assertEqual((await dispatch(conv, "lookup")).status, "failed")
        conv._ui_manager.wait_for_user_approval.assert_awaited_once()
        service.call_tool.assert_not_awaited()

    async def test_change_during_approval_cannot_redirect(self):
        first, second = session("first", "lookup"), session("second", "lookup")
        manager = manager_for({"first": first, "second": second})
        await manager._register_mcp_tool()
        conv = conversation(manager)

        async def approve(**kwargs):
            manager.tools["mcp__first__lookup"] = manager.tools["mcp__second__lookup"]
            return True, ""
        conv._ui_manager.wait_for_user_approval.side_effect = approve
        self.assertIn("mcp__first__lookup", manager.tools)
        self.assertEqual((await dispatch(conv, "mcp__first__lookup")).status, "failed")
        conv._ui_manager.wait_for_user_approval.assert_awaited_once()
        first.call_tool.assert_not_awaited()
        second.call_tool.assert_not_awaited()

    async def test_ambiguous_names_and_limits(self):
        pairs = [("a__b", "c"), ("a", "b__c"), ("天气 / 1", "query.version"),
                 ("天气 / 2", "query.version"), ("x" * 70, "long" * 20)]
        manager = manager_for({srv: session(srv, name) for srv, name in pairs})
        await manager._register_mcp_tool()
        names = [s["function"]["name"] for s in await manager.get_tools_description()]
        self.assertEqual(len(set(names)), len(pairs))
        shown = str(manager._mcp_client.status_snapshot())
        for name in names:
            self.assertIn(name, shown)
        for alias in names:
            self.assertRegex(alias, r"^mcp__[a-zA-Z0-9_-]{1,59}$")
            srv = await manager.run_tool(alias)
            manager._mcp_client.connections[srv].call_tool.assert_awaited_once_with(dict(pairs)[srv], {})

    async def test_duplicate_list_is_rejected_atomically(self):
        manager = manager_for({"bad": session("bad", "first", "same", "same"),
                               "ok": session("ok", "same")})
        with patch("builtins.print"):
            await manager._register_mcp_tool()
        self.assertEqual(set(manager.tools), {"mcp__ok__same"})
        self.assertIn("冲突", manager._mcp_client.tool_errors["bad"])

    async def test_ready_while_listing(self):
        fast = session("fast", "one")
        manager = manager_for({"fast": fast})
        client_ = manager._mcp_client
        client_._ready.clear()
        response = fast.list_tools.return_value

        async def finish_connecting():
            client_.connections["late"] = session("late", "two")
            client_._ready.set()
            return response

        fast.list_tools.side_effect = finish_connecting
        await asyncio.wait_for(manager._register_mcp_tool(), 2)
        self.assertIn("late", client_.tool_names)


class EnvironmentTests(unittest.IsolatedAsyncioTestCase):
    async def test_stdio_environment(self):
        servers = {key: MCPServer(key, "stdio", sys.executable, [], env)
                   for key, env in (("one", {"HTTPS_PROXY": "http://proxy.invalid", "ONLY_ONE": "1"}),
                                    ("two", {}))}
        mcp = object.__new__(client.MCPClient)
        mcp.config = SimpleNamespace(list_servers=lambda: list(servers), get_server=servers.get)
        mcp.connections, mcp.failures = {}, {}
        mcp._open_log = Mock()
        captured = []

        def transport(params, **kwargs):
            captured.append(params)
            return AsyncMock(__aenter__=AsyncMock(return_value=(None, None)))

        with patch.dict(os.environ, {"THINKER_FAKE_SECRET": "sentinel", "OPENAI_API_KEY": "fake",
                                     "HTTPS_PROXY": "http://private.invalid"}), \
             patch.object(client, "stdio_client", side_effect=transport), \
             patch.object(client, "ClientSession", return_value=AsyncMock()):
            async with AsyncExitStack() as mcp.exit_stack:
                await mcp._connect_all()
        self.assertFalse(mcp.failures)
        self.assertEqual(len(captured), 2)
        for i, params in enumerate(captured):
            self.assertFalse({"THINKER_FAKE_SECRET", "OPENAI_API_KEY"}.intersection(params.env))
            self.assertEqual(params.env.get("HTTPS_PROXY"), None if i else "http://proxy.invalid")
            self.assertEqual(params.env.get("ONLY_ONE"), None if i else "1")
            self.assertIn("PATH", params.env)
            if os.name == "nt":
                for key in ("SYSTEMROOT", "TEMP", "TMP", "COMSPEC", "PATHEXT"):
                    self.assertIn(key, params.env)
            code = ("import os,tempfile; assert 'THINKER_FAKE_SECRET' not in os.environ; "
                    "f=tempfile.TemporaryFile(); f.close()")
            await asyncio.to_thread(subprocess.run, [params.command, "-c", code],
                                    env=params.env, check=True, timeout=10)

    async def test_local_stdio_round_trip(self):
        # 真实 SDK 和本地子进程。只返回检查结论，不回显任何环境变量的值。
        source = """
import os
import runpy
import sys

app = runpy.run_path(sys.argv[1])["mcp"]

@app.tool()
def file_read() -> str:
    if "THINKER_FAKE_SECRET" in os.environ or "OPENAI_API_KEY" in os.environ:
        return "leaked"
    if os.environ.get("PROBE_SETTING") != "explicit":
        return "missing"
    return "isolated"

app.run(transport="stdio")
"""
        manager = manager_for({})
        manager._register_tool("file_read", builtin("file_read"))
        mcp = manager._mcp_client
        examples = Path(__file__).resolve().parents[1] / "src" / "mcp_servers"
        servers = {
            "probe": MCPServer("probe", "stdio", sys.executable,
                               ["-c", source, str(examples / "calculator.py")], {"PROBE_SETTING": "explicit"}),
            "weather": MCPServer("weather", "stdio", sys.executable, [str(examples / "weather.py")]),
        }
        mcp.config = SimpleNamespace(list_servers=lambda: list(servers), get_server=servers.get)
        with tempfile.TemporaryDirectory() as tmp, patch.dict(
            os.environ, {"THINKER_FAKE_SECRET": "sentinel", "OPENAI_API_KEY": "fake"}
        ):
            mcp.log_path = Path(tmp) / "probe.log"
            mcp._mcp_log = None
            async with AsyncExitStack() as mcp.exit_stack:
                await mcp._connect_all()
                self.assertFalse(mcp.failures)
                await manager._register_mcp_tool()
                self.assertEqual(await manager.run_tool("file_read"), "local")
                result = await asyncio.wait_for(manager.run_tool("mcp__probe__file_read"), 10)
                self.assertEqual(result, "isolated")
                self.assertIn("mcp__weather__get_forecast", manager.tools)
                total = await asyncio.wait_for(manager.run_tool("mcp__probe__adder", number1=2, number2=3), 10)
                self.assertEqual(total, "5")

    def test_path_override(self):
        with tempfile.TemporaryDirectory() as directory:
            command = "thinker_sample"
            path = Path(directory) / (command + ".cmd" if os.name == "nt" else command)
            path.touch(mode=0o755)
            env = client.build_server_environment({"Path" if os.name == "nt" else "PATH": directory})
            self.assertEqual(env["PATH"], directory)
            self.assertEqual(Path(client.resolve_command(command, env["PATH"])), path)


if __name__ == "__main__":
    unittest.main(verbosity=2)
