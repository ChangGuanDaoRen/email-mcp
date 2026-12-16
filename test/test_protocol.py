import io
import json
import os
import socket
import tempfile
import threading
import unittest
from unittest import mock

from helpers import ROOT, StdioProcess, make_raw_mail, write_vault

import server
from email_mcp import protocol
from email_mcp.config import SERVER_NAME, SERVER_VERSION

MODERN_META = {
    "io.modelcontextprotocol/protocolVersion": "2026-07-28",
    "io.modelcontextprotocol/clientCapabilities": {},
    "io.modelcontextprotocol/clientInfo": {"name": "test-client", "version": "1.0.0"},
}


def modern_params(extra=None):
    params = {"_meta": dict(MODERN_META)}
    if extra:
        params.update(extra)
    return params


def legacy_init_params(extra=None):
    params = {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "test-client", "version": "1.0.0"},
    }
    if extra:
        params.update(extra)
    return params


class ProtocolUnitTests(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.config = mock.Mock(max_inflight=1)
        self.vault = tempfile.TemporaryDirectory(prefix="email-mcp-proto-")
        self.addCleanup(self.vault.cleanup)
        self.vault_path = write_vault(
            self.vault.name,
            {
                "qq": {
                    "address": "user@example.com",
                    "username": "user@example.com",
                    "password": "unit-secret-password",
                    "imap": {"host": "imap.example.com", "port": 993, "tls": True},
                    "smtp": {"host": "smtp.example.com", "port": 465, "tls": True},
                }
            },
        )
        self.env = mock.patch.dict(os.environ, {"EMAIL_VAULT_PATH": self.vault_path}, clear=False)
        self.env.start()
        self.addCleanup(self.env.stop)

    def req(self, obj, call_tool=None, list_tools=None):
        if call_tool is None and list_tools is None:
            return server.handle_request(obj)
        return protocol.handle_request(
            obj,
            call_tool=call_tool or (lambda name, args, **kw: {"ok": True}),
            list_tools=list_tools or server.list_tools,
            server_name=SERVER_NAME,
            server_version=SERVER_VERSION,
        )

    def test_jsonrpc_ids_and_envelope(self):
        for bad_id in [None, 1.5, True, [1], {"a": 1}, 9007199254740992]:
            out = self.req({"jsonrpc": "2.0", "id": bad_id, "method": "ping"})
            self.assertEqual(out["error"]["code"], -32600)
            self.assertIsNone(out["id"])
        for bad_msg in [[], "x", None, 3]:
            out = self.req(bad_msg)
            self.assertEqual(out["error"]["code"], -32600)
        out = self.req({"jsonrpc": "1.0", "id": 1, "method": "ping"})
        self.assertEqual(out["error"]["code"], -32600)
        out = self.req({"jsonrpc": "2.0", "id": 1, "method": "ping", "params": []})
        self.assertEqual(out["error"]["code"], -32602)
        out = self.req({"jsonrpc": "2.0", "id": 1, "method": "nope"})
        self.assertEqual(out["error"]["code"], -32601)
        # 通知绝不回复
        self.assertIsNone(self.req({"jsonrpc": "2.0", "method": "notifications/initialized"}))
        self.assertIsNone(self.req({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 1}}))

    def test_stdio_raw_invalid_lines_do_not_crash(self):
        lines = [b"{bad json\n", b"[]\n", b"null\n", b'"str"\n', b"null\n"]
        data_in = io.BytesIO(b"".join(lines))
        data_out = io.BytesIO()
        srv = protocol.McpStdioServer(call_tool=lambda *a, **k: {}, list_tools=server.list_tools, max_inflight=1)
        self.assertEqual(srv.serve(data_in, data_out), 0)
        replies = [json.loads(line) for line in data_out.getvalue().decode("utf-8").splitlines() if line]
        self.assertEqual(len(replies), 5)
        self.assertEqual(replies[0]["error"]["code"], -32700)
        for reply in replies[1:]:
            self.assertEqual(reply["error"]["code"], -32600)
            self.assertEqual(reply["jsonrpc"], "2.0")

    def test_legacy_initialize_and_progress_token_remains_legacy(self):
        seen = []
        srv = server
        init = self.req(
            {"jsonrpc": "2.0", "id": 1, "method": "initialize",
             "params": {**legacy_init_params({"protocolVersion": "1900-01-01"}), "_meta": {"progressToken": "p"}}}
        )
        self.assertEqual(init["result"]["protocolVersion"], protocol.LEGACY_PROTOCOL_VERSIONS[0])
        self.assertEqual(init["result"]["serverInfo"]["version"], SERVER_VERSION)
        self.assertIn("instructions", init["result"])
        self.assertNotIn("resultType", init["result"])

        out = self.req(
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {"_meta": {"progressToken": 9}}}
        )
        self.assertIn("tools", out["result"])
        self.assertNotIn("resultType", out["result"])
        self.assertNotIn("ttlMs", out["result"])
        self.assertNotIn("cacheScope", out["result"])

        out = self.req(
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
             "params": {"name": "email_list_accounts", "arguments": {}, "_meta": {"progressToken": 1}}}
        )
        self.assertFalse(out["result"].get("isError"))
        self.assertNotIn("resultType", out["result"])
        self.assertNotIn("_meta", out["result"])

    def test_modern_discover_list_ping_call_and_cache_fields(self):
        tools = [{"name": "email_list_accounts"}]
        out = self.req({"jsonrpc": "2.0", "id": 1, "method": "server/discover", "params": modern_params()}, list_tools=lambda: tools)
        result = out["result"]
        self.assertEqual(result["resultType"], "complete")
        self.assertEqual(result["supportedVersions"], ["2026-07-28"])
        self.assertEqual(result["capabilities"], {"tools": {"listChanged": False}})
        self.assertEqual(result["ttlMs"], 3600000)
        self.assertEqual(result["cacheScope"], "public")
        self.assertEqual(result["_meta"]["io.modelcontextprotocol/serverInfo"], {"name": SERVER_NAME, "version": SERVER_VERSION})

        listed = self.req({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": modern_params()}, list_tools=lambda: tools)
        lr = listed["result"]
        self.assertEqual(lr["resultType"], "complete")
        self.assertEqual(lr["ttlMs"], 60000)
        self.assertEqual(lr["cacheScope"], "private")
        self.assertEqual(lr["tools"], tools)
        self.assertEqual(lr["_meta"]["io.modelcontextprotocol/serverInfo"], {"name": SERVER_NAME, "version": SERVER_VERSION})

        ping = self.req({"jsonrpc": "2.0", "id": 3, "method": "ping", "params": modern_params()})
        self.assertEqual(ping["error"]["code"], -32601)
        self.assertNotIn("result", ping)

        call = self.req(
            {"jsonrpc": "2.0", "id": 4, "method": "tools/call",
             "params": modern_params({"name": "email_list_accounts", "arguments": {}})},
            call_tool=lambda name, args, **kw: (self.calls.append(name) or {"ok": True}),
        )
        cr = call["result"]
        self.assertEqual(cr["resultType"], "complete")
        self.assertFalse(cr.get("isError"))
        self.assertEqual(cr["structuredContent"], {"ok": True})
        self.assertEqual(self.calls, ["email_list_accounts"])
        self.assertNotIn("ttlMs", cr)
        self.assertNotIn("cacheScope", cr)

    def test_modern_meta_validation_and_unsupported_version(self):
        cases = [
            ("server/discover", {}, -32602),
            ("tools/call", {"name": "x", "arguments": {}, "_meta": {"io.modelcontextprotocol/clientCapabilities": {}}}, -32602),
            ("tools/call", {"name": "x", "arguments": {}, "_meta": {"io.modelcontextprotocol/protocolVersion": "2026-07-28"}}, -32602),
            ("tools/call", modern_params({"name": "x", "arguments": {}, "_meta": {"io.modelcontextprotocol/protocolVersion": "2026-07-28", "io.modelcontextprotocol/clientCapabilities": []}}), -32602),
            ("tools/call", modern_params({"name": "x", "arguments": {}, "_meta": {**MODERN_META, "io.modelcontextprotocol/clientInfo": {"name": "n"}}}), -32602),
            ("tools/call", modern_params({"name": "x", "arguments": {}, "_meta": {**MODERN_META, "io.modelcontextprotocol/protocolVersion": "1900-01-01"}}), -32022),
            ("tools/call", modern_params({"name": "x", "arguments": {}, "_meta": {"io.modelcontextprotocol/forged": 1}}), -32602),
            ("tools/call", modern_params({"name": "x", "arguments": {}, "_meta": []}), -32602),
        ]
        for method, params, code in cases:
            out = self.req({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}, call_tool=lambda *a, **k: {"ok": True})
            self.assertEqual(out["error"]["code"], code, params)
        out = self.req(
            {"jsonrpc": "2.0", "id": 2, "method": "server/discover",
             "params": {"_meta": {**MODERN_META, "io.modelcontextprotocol/protocolVersion": "1900-01-01"}}}
        )
        self.assertEqual(out["error"]["code"], -32022)
        self.assertEqual(out["error"]["data"], {"supported": ["2026-07-28"], "requested": "1900-01-01"})

    def test_legacy_initialize_validation(self):
        bad_cases = [
            (1, None),
            (2, {}),
            (3, {"protocolVersion": "", "capabilities": {}, "clientInfo": {"name": "a", "version": "1"}}),
            (4, {"protocolVersion": "2025-06-18", "clientInfo": {"name": "a", "version": "1"}}),
            (5, {"protocolVersion": "2025-06-18", "capabilities": [], "clientInfo": {"name": "a", "version": "1"}}),
            (6, {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {}}),
            (7, {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "", "version": "1"}}),
            (8, {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "a", "version": ""}}),
            (9, {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": []}),
        ]
        for msg_id, params in bad_cases:
            msg = {"jsonrpc": "2.0", "id": msg_id, "method": "initialize"}
            if params is not None:
                msg["params"] = params
            out = self.req(msg)
            self.assertEqual(out["error"]["code"], -32602, params)
        out = self.req({"jsonrpc": "2.0", "id": 20, "method": "initialize",
                        "params": legacy_init_params({"protocolVersion": "1999-01-01", "extra": True})})
        self.assertEqual(out["result"]["protocolVersion"], "2025-11-25")
        self.assertNotIn("resultType", out["result"])

    def test_legacy_ping_and_modern_ping(self):
        out = self.req({"jsonrpc": "2.0", "id": 1, "method": "ping"})
        self.assertEqual(out["result"], {})
        out = self.req({"jsonrpc": "2.0", "id": 2, "method": "ping", "params": {"_meta": {"progressToken": "p"}}})
        self.assertEqual(out["result"], {})
        out = self.req({"jsonrpc": "2.0", "id": 3, "method": "ping", "params": modern_params()})
        self.assertEqual(out["error"]["code"], -32601)
        self.assertNotIn("result", out)
        out = self.req({"jsonrpc": "2.0", "id": 4, "method": "ping", "params": {"_meta": {"io.modelcontextprotocol/clientCapabilities": {}}}})
        self.assertEqual(out["error"]["code"], -32602)
        out = self.req({"jsonrpc": "2.0", "id": 5, "method": "ping", "params": {"_meta": {**MODERN_META, "io.modelcontextprotocol/protocolVersion": "1900-01-01"}}})
        self.assertEqual(out["error"]["code"], -32022)

    def test_tool_errors_are_tool_results_not_protocol_errors(self):
        def fail(name, args, **kw):
            raise server.EmailError("EMAIL_BAD: 失败", "EMAIL_BAD")

        out = self.req({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                        "params": {"name": "email_list_accounts", "arguments": {}}}, call_tool=fail)
        self.assertNotIn("error", out)
        self.assertTrue(out["result"]["isError"])
        self.assertIn("EMAIL_BAD", out["result"]["content"][0]["text"])

        modern = self.req({"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                           "params": modern_params({"name": "email_list_accounts", "arguments": {}})}, call_tool=fail)
        self.assertEqual(modern["result"]["resultType"], "complete")
        self.assertTrue(modern["result"]["isError"])
        self.assertEqual(modern["result"]["_meta"]["io.modelcontextprotocol/serverInfo"], {
            "name": SERVER_NAME, "version": SERVER_VERSION,
        })

    def test_tool_annotations_and_write_default_closed(self):
        names = [t["name"] for t in server.list_tools()]
        self.assertNotIn("email_send", names)
        self.assertNotIn("email_mark_read", names)
        with self.assertRaises(server.EmailError) as ctx:
            server.call_tool("email_send", {"account": "qq", "to": "a@example.com", "subject": "s", "body": "b"})
        self.assertEqual(ctx.exception.code, "EMAIL_WRITE_DISABLED")
        with mock.patch.dict(os.environ, {"EMAIL_MCP_ENABLE_WRITE": "1"}):
            tools = {t["name"]: t for t in server.list_tools()}
            self.assertIn("email_send", tools)
            self.assertIn("email_mark_read", tools)
            self.assertEqual(tools["email_send"]["annotations"], {
                "readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": True,
            })
            self.assertEqual(tools["email_mark_read"]["annotations"], {
                "readOnlyHint": False, "idempotentHint": True, "openWorldHint": True,
            })
            self.assertEqual(tools["email_read_message"]["annotations"], {
                "readOnlyHint": True, "destructiveHint": False, "openWorldHint": True,
            })
            with mock.patch.dict(os.environ, {"EMAIL_MCP_READONLY": "1"}):
                names = [t["name"] for t in server.list_tools()]
                self.assertNotIn("email_send", names)
                with self.assertRaises(server.EmailError) as ctx2:
                    server.call_tool("email_mark_read", {"account": "qq", "uid": 1})
                self.assertEqual(ctx2.exception.code, "EMAIL_READONLY")


class ProtocolProcessTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="email-mcp-child-")
        self.addCleanup(self.tmp.cleanup)
        self.vault = write_vault(
            self.tmp.name,
            {
                "qq": {
                    "address": "user@example.com",
                    "username": "user@example.com",
                    "password": "child-fake-password-123",
                    "imap": {"host": "imap.example.com", "port": 993, "tls": True},
                    "smtp": {"host": "smtp.example.com", "port": 465, "tls": True},
                }
            },
        )

    def test_real_stdio_child_dual_protocol_and_malformed_json(self):
        child = StdioProcess(self.vault)
        self.addCleanup(child.close)
        child.send_raw("{not json")
        self.assertEqual(child.recv()["error"]["code"], -32700)
        for raw in ["[]", "null", '"text"']:
            child.send_raw(raw)
            self.assertEqual(child.recv()["error"]["code"], -32600)

        # 真实 McpStdioServer 路径同样校验旧版 initialize 必填结构
        child.send({"jsonrpc": "2.0", "id": 90, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}})
        bad_init = child.recv()
        self.assertEqual(bad_init["error"]["code"], -32602)
        child.send({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": legacy_init_params({"protocolVersion": "1900-01-01"})})
        init = child.recv()
        self.assertEqual(init["result"]["protocolVersion"], "2025-11-25")
        self.assertIn("instructions", init["result"])
        child.send({"jsonrpc": "2.0", "method": "notifications/initialized"})

        child.send({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {"_meta": {"progressToken": "p"}}})
        legacy_tools = child.recv()["result"]
        self.assertNotIn("resultType", legacy_tools)
        self.assertNotIn("ttlMs", legacy_tools)
        self.assertNotIn("email_send", [t["name"] for t in legacy_tools["tools"]])

        child.send({"jsonrpc": "2.0", "id": 3, "method": "server/discover", "params": modern_params()})
        discover = child.recv()["result"]
        self.assertEqual(discover["resultType"], "complete")
        self.assertEqual(discover["cacheScope"], "public")

        child.send({"jsonrpc": "2.0", "id": 31, "method": "ping", "params": modern_params()})
        modern_ping = child.recv()
        self.assertEqual(modern_ping["error"]["code"], -32601)
        self.assertNotIn("result", modern_ping)
        child.send({"jsonrpc": "2.0", "id": 32, "method": "ping", "params": {"_meta": {"io.modelcontextprotocol/clientCapabilities": {}}}})
        self.assertEqual(child.recv()["error"]["code"], -32602)
        child.send({"jsonrpc": "2.0", "id": 33, "method": "ping", "params": {
            "_meta": {**MODERN_META, "io.modelcontextprotocol/protocolVersion": "1900-01-01"}}})
        self.assertEqual(child.recv()["error"]["code"], -32022)

        child.send({"jsonrpc": "2.0", "id": 30, "method": "ping", "params": modern_params()})
        modern_ping = child.recv()
        self.assertEqual(modern_ping["error"]["code"], -32601)
        self.assertNotIn("result", modern_ping)

        child.send({"jsonrpc": "2.0", "id": 4, "method": "tools/list", "params": modern_params()})
        modern_list = child.recv()["result"]
        self.assertEqual(modern_list["resultType"], "complete")
        self.assertEqual(modern_list["ttlMs"], 60000)
        self.assertEqual(modern_list["cacheScope"], "private")
        self.assertNotIn("email_send", [t["name"] for t in modern_list["tools"]])

        child.send({"jsonrpc": "2.0", "id": 5, "method": "tools/call",
                    "params": {"name": "email_list_accounts", "arguments": {}}})
        out = child.recv()
        self.assertFalse(out["result"].get("isError"))
        self.assertEqual(out["result"]["structuredContent"]["accounts"][0]["id"], "qq")

        child.send({"jsonrpc": "2.0", "id": 6, "method": "tools/call",
                    "params": {"name": "email_send", "arguments": {
                        "account": "qq", "to": "a@example.com", "subject": "s", "body": "b"}}})
        denied = child.recv()["result"]
        self.assertTrue(denied["isError"])
        self.assertIn("EMAIL_WRITE_DISABLED", denied["content"][0]["text"])

        child.send({"jsonrpc": "2.0", "id": 7, "method": "server/discover",
                    "params": {"_meta": {**MODERN_META, "io.modelcontextprotocol/protocolVersion": "1900-01-01"}}})
        err = child.recv()["error"]
        self.assertEqual(err["code"], -32022)
        child.send({"jsonrpc": "2.0", "id": 8, "method": "ping"})
        self.assertEqual(child.recv()["result"], {})


class SlowProxy:
    """本地假 HTTP CONNECT 代理：接受连接并阻塞等待取消关闭。"""

    def __init__(self):
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(5)
        self.port = self.sock.getsockname()[1]
        self.connections = []
        self.closed = threading.Event()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _handle(self, conn):
        try:
            conn.settimeout(0.2)
            buf = b""
            while b"\r\n\r\n" not in buf and not self._stop.is_set():
                try:
                    chunk = conn.recv(1024)
                except socket.timeout:
                    continue
                if not chunk:
                    self.closed.set()
                    return
                buf += chunk
            # 故意不返回 CONNECT 响应，保持阻塞直到客户端取消关闭 socket。
            while not self._stop.is_set():
                try:
                    chunk = conn.recv(1024)
                except socket.timeout:
                    continue
                if not chunk:
                    self.closed.set()
                    return
        finally:
            try:
                conn.close()
            except Exception:
                pass

    def _run(self):
        self.sock.settimeout(0.2)
        while not self._stop.is_set():
            try:
                conn, _ = self.sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            self.connections.append(conn)
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def close(self):
        self._stop.set()
        try:
            self.sock.close()
        except Exception:
            pass
        for conn in self.connections:
            try:
                conn.close()
            except Exception:
                pass
        self._thread.join(timeout=2)


class ProtocolConcurrencyProcessTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="email-mcp-cancel-")
        self.addCleanup(self.tmp.cleanup)
        self.proxy = SlowProxy()
        self.addCleanup(self.proxy.close)
        self.vault = write_vault(
            self.tmp.name,
            {
                "qq": {
                    "address": "user@example.com",
                    "username": "user@example.com",
                    "password": "cancel-test-password",
                    "imap": {"host": "imap.example.com", "port": 993, "tls": True},
                    "smtp": {"host": "smtp.example.com", "port": 465, "tls": True},
                    "proxy": f"http://127.0.0.1:{self.proxy.port}",
                }
            },
        )

    def test_real_child_busy_duplicate_cancel_and_recovery(self):
        child = StdioProcess(self.vault, {"EMAIL_MCP_MAX_INFLIGHT": "1", "EMAIL_TIMEOUT": "10"})
        self.addCleanup(child.close)
        child.send({"jsonrpc": "2.0", "id": 10, "method": "tools/call",
                    "params": {"name": "email_list_mailboxes", "arguments": {"account": "qq"}}})
        # 等代理真正建立连接，任务仍在途
        deadline = __import__("time").time() + 5
        while not self.proxy.connections and __import__("time").time() < deadline:
            __import__("time").sleep(0.02)
        self.assertTrue(self.proxy.connections)

        child.send({"jsonrpc": "2.0", "id": 11, "method": "ping"})
        self.assertEqual(child.recv_for_id(11)["result"], {})
        child.send({"jsonrpc": "2.0", "id": 12, "method": "tools/call",
                    "params": {"name": "email_list_mailboxes", "arguments": {"account": "qq"}}})
        busy = child.recv_for_id(12)
        self.assertEqual(busy["error"]["code"], -32000)
        child.send({"jsonrpc": "2.0", "id": 10, "method": "tools/call",
                    "params": {"name": "email_list_mailboxes", "arguments": {"account": "qq"}}})
        self.assertEqual(child.recv_for_id(10)["error"]["code"], -32600)
        # 所有带 ID 的同步方法也必须与在途 tools/call 共用 ID 冲突检查
        conflicts = [
            {"jsonrpc": "2.0", "id": 10, "method": "ping"},
            {"jsonrpc": "2.0", "id": 10, "method": "tools/list", "params": {"_meta": {"progressToken": "p"}}},
            {"jsonrpc": "2.0", "id": 10, "method": "initialize", "params": legacy_init_params()},
            {"jsonrpc": "2.0", "id": 10, "method": "server/discover", "params": modern_params()},
            {"jsonrpc": "2.0", "id": 10, "method": "unknown/method"},
        ]
        for conflict in conflicts:
            child.send(conflict)
            resp = child.recv_for_id(10)
            self.assertEqual(resp["error"]["code"], -32600, conflict["method"])
            self.assertNotIn("result", resp)
        # 同步 ping 不同 ID 在并发槽占满时仍可正常响应
        child.send({"jsonrpc": "2.0", "id": 13, "method": "ping"})
        self.assertEqual(child.recv_for_id(13)["result"], {})
        child.send({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 10}})
        self.assertTrue(self.proxy.closed.wait(timeout=10), "取消应关闭进行中的代理连接")
        # 取消的任务不得返回响应，且槽位在任务退出后释放
        child.send({"jsonrpc": "2.0", "id": 99, "method": "ping"})
        self.assertEqual(child.recv_for_id(99)["result"], {})
        # 等待任务真正退出释放槽位；期间同 ID 只能被拒绝，不得收到被取消任务的成功响应
        # 槽位释放后同 ID 重新调用 email_list_accounts 成功。
        deadline = __import__("time").time() + 5
        finally_out = None
        next_id = 10
        while __import__("time").time() < deadline:
            child.send({"jsonrpc": "2.0", "id": next_id, "method": "tools/call",
                        "params": {"name": "email_list_accounts", "arguments": {}}})
            wait_until = __import__("time").time() + 0.3
            while __import__("time").time() < wait_until:
                try:
                    msg = child.lines.get(timeout=0.05)
                except Exception:
                    continue
                obj = json.loads(msg.decode("utf-8"))
                if obj.get("id") != next_id:
                    continue
                if "result" in obj:
                    finally_out = obj
                    break
                if obj.get("error", {}).get("code") in (-32600, -32000):
                    break
            if finally_out is not None:
                break
        self.assertIsNotNone(finally_out, "取消任务退出后槽位应释放")
        self.assertFalse(finally_out["result"].get("isError"))
        child.send({"jsonrpc": "2.0", "id": 100, "method": "ping"})
        self.assertEqual(child.recv_for_id(100)["result"], {})
        self.assertEqual(child.proc.poll(), None)
        self.assertEqual(child.stderr_text(), "")

    def test_child_shutdown_cancels_inflight_and_exits(self):
        child = StdioProcess(self.vault, {"EMAIL_MCP_MAX_INFLIGHT": "2", "EMAIL_TIMEOUT": "10"})
        self.addCleanup(child.close)
        child.send({"jsonrpc": "2.0", "id": 51, "method": "tools/call",
                    "params": {"name": "email_list_mailboxes", "arguments": {"account": "qq"}}})
        deadline = __import__("time").time() + 5
        while not self.proxy.connections and __import__("time").time() < deadline:
            __import__("time").sleep(0.02)
        self.assertTrue(self.proxy.connections)
        child.proc.stdin.close()
        child.proc.wait(timeout=10)
        child._out_thread.join(timeout=2)
        child._err_thread.join(timeout=2)
        self.assertTrue(self.proxy.closed.wait(timeout=5))
        # 关闭阶段不得泄漏任何 stdout 响应
        leftover = []
        while not child.lines.empty():
            leftover.append(child.lines.get_nowait())
        self.assertEqual(leftover, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
