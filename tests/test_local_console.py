"""本地 Web 控制台测试：127.0.0.1 回环、token 鉴权、CSRF、受控操作。

全部在临时目录 + 随机端口回环运行，不发外部请求，不启动
Listener/SCM。CLI 子进程 encoding=utf-8。
"""
import http.client
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from xg_platform.local_console import (  # noqa: E402
    ConsoleError, LocalConsoleServer, collect_overview)
from xg_platform.observability import (  # noqa: E402
    AlertStore, verify_audit_chains)
from xg_platform.write_approval import WriteApprovalGate  # noqa: E402

TOKEN = "test-token-0123456789abcdef"


class LocalConsoleTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.data = self.root / "data"
        (self.root / "config").mkdir(parents=True)
        (self.root / "docs").mkdir()
        self.data.mkdir()
        (self.root / "config" / "agents.json").write_text(
            (ROOT / "config" / "agents.json").read_text(
                encoding="utf-8"), encoding="utf-8")
        (self.root / "README.md").write_text(
            "# 测试项目\n", encoding="utf-8")
        self.server = LocalConsoleServer(
            root=self.root, data_dir=self.data, port=0, token=TOKEN)
        self.server.start()
        self.addCleanup(self.server.shutdown)

    def _request(self, method, path, *, token=TOKEN, csrf=True,
                 body=None, headers=None, raw_body=None):
        conn = http.client.HTTPConnection(
            "127.0.0.1", self.server.port, timeout=30)
        all_headers = dict(headers or {})
        if token is not None:
            all_headers["X-XG-Token"] = token
        if csrf:
            all_headers["X-XG-Console"] = "1"
        payload = raw_body
        if body is not None:
            payload = json.dumps(body).encode("utf-8")
            all_headers.setdefault("Content-Type", "application/json")
        conn.request(method, path, body=payload, headers=all_headers)
        response = conn.getresponse()
        raw = response.read()
        conn.close()
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            parsed = raw.decode("utf-8", errors="replace")
        return response.status, parsed

    # ---------------------------------------------------------- 绑定
    def test_binds_loopback_only_and_rejects_other_hosts(self):
        self.assertEqual(
            self.server._httpd.server_address[0], "127.0.0.1")
        self.assertGreater(self.server.port, 0)
        for host in ("0.0.0.0", "192.168.1.10", ""):
            with self.assertRaises(ConsoleError):
                LocalConsoleServer(root=self.root, data_dir=self.data,
                                   token=TOKEN, host=host)
        with self.assertRaises(ConsoleError):
            LocalConsoleServer(root=self.root, data_dir=self.data,
                               token="short")

    # ---------------------------------------------------------- 鉴权
    def test_unauthorized_rejected_without_data(self):
        for token in (None, "wrong-token-0123456789"):
            status, payload = self._request(
                "GET", "/api/overview", token=token)
            self.assertEqual(status, 401)
            self.assertNotIn("health", payload)
            status, page = self._request("GET", "/", token=token)
            self.assertEqual(status, 401)
            self.assertNotIn("COMMAND", page)
            status, _ = self._request(
                "POST", "/api/chat", token=token,
                body={"text": "查看项目结构"})
            self.assertEqual(status, 401)
        # 带 token 的页面与接口正常
        status, page = self._request("GET", f"/?token={TOKEN}",
                                     token=None)
        self.assertEqual(status, 200)
        self.assertIn("本地控制台", page)
        self.assertIn("COMMAND", page)
        status, _ = self._request("GET", "/api/overview")
        self.assertEqual(status, 200)
        # Bearer 形式同样可用
        status, _ = self._request(
            "GET", "/api/overview", token=None,
            headers={"Authorization": f"Bearer {TOKEN}"})
        self.assertEqual(status, 200)

    def test_bad_host_header_rejected(self):
        status, _ = self._request(
            "GET", "/api/overview",
            headers={"Host": "evil.example.com"})
        self.assertEqual(status, 403)

    # ---------------------------------------------------------- 数据
    def test_overview_aggregates_platform_state(self):
        AlertStore(self.data / "agent_state.sqlite3").raise_alert(
            source="test", severity="warning", category="demo",
            message="测试告警")
        status, payload = self._request("GET", "/api/overview")
        self.assertEqual(status, 200)
        for key in ("generated_at", "health", "alerts", "evaluation",
                    "approvals", "skills", "plugins", "tasks",
                    "goals", "memory"):
            self.assertIn(key, payload)
        self.assertEqual(payload["alerts"]["unacknowledged"], 1)
        self.assertIn("score", payload["health"])
        # 聚合函数直调同样降级不崩
        overview = collect_overview(self.root, self.data)
        self.assertEqual(overview["alerts"]["unacknowledged"], 1)

    # ---------------------------------------------------------- 对话
    def test_chat_endpoint_runs_through_chat_service(self):
        status, payload = self._request(
            "POST", "/api/chat", body={"text": "查看项目结构"})
        self.assertEqual(status, 200)
        self.assertIn(payload["status"], ("completed", "planned"))
        self.assertIn("summary", payload)
        # 空文本拒绝
        status, _ = self._request("POST", "/api/chat",
                                  body={"text": "  "})
        self.assertEqual(status, 400)

    def test_write_intent_still_blocked_by_safety_gate(self):
        status, payload = self._request(
            "POST", "/api/chat",
            body={"text": "删除 README.md"})
        self.assertEqual(status, 200)
        self.assertEqual(payload["status"], "blocked_write")
        self.assertEqual(
            (self.root / "README.md").read_text(encoding="utf-8"),
            "# 测试项目\n")

    # ------------------------------------------------------ CSRF/上限
    def test_csrf_and_body_limits(self):
        # 缺自定义头 → 403（跨站表单伪造不了）
        status, _ = self._request(
            "POST", "/api/alerts/ack", csrf=False,
            body={"alert_id": "x"})
        self.assertEqual(status, 403)
        # 跨站 Origin → 403
        status, _ = self._request(
            "POST", "/api/alerts/ack",
            headers={"Origin": "http://evil.example.com"},
            body={"alert_id": "x"})
        self.assertEqual(status, 403)
        # 超限请求体 → 413
        status, _ = self._request(
            "POST", "/api/chat",
            raw_body=b'{"text":"' + b"a" * 70000 + b'"}',
            headers={"Content-Type": "application/json"})
        self.assertEqual(status, 413)
        # 非 JSON → 400
        status, _ = self._request(
            "POST", "/api/chat", raw_body=b"text=hi",
            headers={"Content-Type": "application/x-www-form-urlencoded"})
        self.assertEqual(status, 400)
        # 不支持的方法 → 405
        status, _ = self._request("DELETE", "/api/overview")
        self.assertEqual(status, 405)

    # ------------------------------------------------------ 告警确认
    def test_alert_acknowledge(self):
        alert = AlertStore(self.data / "agent_state.sqlite3") \
            .raise_alert(source="test", severity="critical",
                         category="demo", message="待确认")
        status, payload = self._request(
            "POST", "/api/alerts/ack",
            body={"alert_id": alert["alert_id"]})
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])
        # 重复确认 → 404
        status, _ = self._request(
            "POST", "/api/alerts/ack",
            body={"alert_id": alert["alert_id"]})
        self.assertEqual(status, 404)

    # ---------------------------------------------------------- 审批
    def _submit_pending(self):
        gate = WriteApprovalGate(
            root=self.root, db_path=self.data / "approvals.sqlite3",
            enabled=True)
        return gate.submit(agent_id="engineering",
                           path="docs/note.md",
                           content="# 控制台审批测试\n",
                           summary="新增说明")

    def test_approval_decide_requires_second_confirmation(self):
        request = self._submit_pending()
        # 无二次确认 → 400，请求仍 pending
        status, _ = self._request(
            "POST", "/api/approvals/decide",
            body={"request_id": request["request_id"],
                  "approve": True})
        self.assertEqual(status, 400)
        status, payload = self._request("GET", "/api/approvals")
        self.assertEqual(status, 200)
        self.assertEqual(len(payload["requests"]), 1)
        self.assertIn("diff_preview", payload["requests"][0])
        # 二次确认后批准：仅作决定，不直接落盘
        status, payload = self._request(
            "POST", "/api/approvals/decide",
            body={"request_id": request["request_id"],
                  "approve": True, "confirm": True,
                  "expected_content_sha256":
                      request["content_sha256"]})
        self.assertEqual(status, 200)
        self.assertEqual(payload["request"]["status"], "approved")
        self.assertEqual(payload["request"]["decided_by"], "console")
        self.assertFalse((self.root / "docs" / "note.md").exists())
        # 重复决定 → 409（审批门拒绝）
        status, _ = self._request(
            "POST", "/api/approvals/decide",
            body={"request_id": request["request_id"],
                  "approve": False, "confirm": True,
                  "expected_content_sha256":
                      request["content_sha256"]})
        self.assertEqual(status, 409)

    def test_approval_reject(self):
        request = self._submit_pending()
        status, payload = self._request(
            "POST", "/api/approvals/decide",
            body={"request_id": request["request_id"],
                  "approve": False, "confirm": True,
                  "expected_content_sha256":
                      request["content_sha256"]})
        self.assertEqual(status, 200)
        self.assertEqual(payload["request"]["status"], "rejected")
        self.assertFalse((self.root / "docs" / "note.md").exists())

    # ---------------------------------------------------------- 审计
    def test_read_write_audit_separated_with_hash_chain(self):
        self._request("GET", "/api/overview")
        self._request("POST", "/api/alerts/ack",
                      body={"alert_id": "missing"})
        self._request("GET", "/api/overview", token=None)
        rows = self.server.audit.recent(20)
        kinds = {(r["kind"], r["endpoint"]) for r in rows}
        self.assertIn(("read", "/api/overview"), kinds)
        self.assertIn(("write", "/api/alerts/ack"), kinds)
        self.assertIn(("auth_rejected", "/api/overview"), kinds)
        # 审计不落 token
        self.assertNotIn(TOKEN, json.dumps(rows, ensure_ascii=False))
        chains = {c["table"]: c
                  for c in verify_audit_chains(self.data)}
        self.assertTrue(chains["console_audit"]["ok"],
                        chains["console_audit"])
        self.assertGreaterEqual(chains["console_audit"]["rows"], 3)

    # ------------------------------------------------- 手机端首页
    def test_mobile_home_page_elements(self):
        status, page = self._request(
            "GET", f"/?token={TOKEN}", token=None)
        self.assertEqual(status, 200)
        for marker in ("轩哥AI智能体平台", "让AI为你工作，创造更大价值",
                       "兄弟", "开始任务", "智能对话", "任务管理",
                       "智能体团队", "自动化控制", "运行状态",
                       "今日完成任务", "进行中任务", "成功率",
                       "最近任务", "底部导航", "首页", "工作台",
                       "发布任务", "消息", "我的", "机器人吉祥物",
                       'name="viewport"'):
            self.assertIn(marker, page)
        # 零外部资源：无外链脚本/样式/图片/字体
        for forbidden in ("http://", "https://", "<link", "src=\"//",
                          "@import", "url(http", "url(//", "src=\"http"):
            self.assertNotIn(forbidden, page)

    def test_overview_home_queue_rules_fields(self):
        AlertStore(self.data / "agent_state.sqlite3").raise_alert(
            source="test", severity="warning", category="demo",
            message="角标告警")
        status, payload = self._request("GET", "/api/overview")
        self.assertEqual(status, 200)
        home = payload["home"]
        for key in ("greeting", "today_completed", "in_progress",
                    "success_rate", "health_score", "health_status",
                    "system_ok", "unacknowledged_alerts"):
            self.assertIn(key, home)
        self.assertTrue(home["greeting"].endswith("，兄弟！"))
        self.assertIn(home["greeting"][:3],
                      ("早上好", "下午好", "晚上好"))
        self.assertEqual(home["unacknowledged_alerts"], 1)
        self.assertEqual(home["today_completed"], 0)
        self.assertIn("counts", payload["queue"])
        self.assertIn("tasks", payload["queue"])
        self.assertIn("rules", payload["rules"])
        self.assertIn("enabled_count", payload["rules"])

    # ---------------------------------------------- 交互深化
    def test_interaction_elements_and_no_external_resources(self):
        status, page = self._request(
            "GET", f"/?token={TOKEN}", token=None)
        self.assertEqual(status, 200)
        for marker in ("快捷指令", "data-quick", "巡检", "健康",
                       "周报", "状态", "chat-cards", "typeInto",
                       "typing-caret", "prefers-reduced-motion",
                       "wb-search", "全部展开", "全部折叠",
                       "hidden-by-search", "initFolding",
                       "alert-summary", "ack-all", "ack-critical",
                       "全部确认", "仅确认 critical",
                       "外观设置", "theme-seg", "font-seg",
                       'data-theme="light"', 'data-font="large"',
                       "xg-console-theme", "xg-console-font",
                       "localStorage"):
            self.assertIn(marker, page)
        for forbidden in ("http://", "https://", "<link",
                          "@import", "url(http", "url(//"):
            self.assertNotIn(forbidden, page)
        # 鉴权不变：无 token 仍 401 且不泄页面
        status, page = self._request("GET", "/", token=None)
        self.assertEqual(status, 401)
        self.assertNotIn("快捷指令", page)

    def test_alert_one_click_ack_flow(self):
        store = AlertStore(self.data / "agent_state.sqlite3")
        store.raise_alert(source="test", severity="critical",
                          category="demo", message="危急告警")
        store.raise_alert(source="test", severity="warning",
                          category="demo", message="普通告警")
        status, payload = self._request("GET", "/api/overview")
        self.assertEqual(status, 200)
        self.assertEqual(payload["alerts"]["unacknowledged"], 2)
        ids = [a["alert_id"] for a in payload["alerts"]["alerts"]
               if not a["acknowledged"]]
        self.assertEqual(len(ids), 2)
        # 一键流即逐条走既有 ack 接口（token+CSRF 不变）
        for alert_id in ids:
            status, _ = self._request(
                "POST", "/api/alerts/ack", body={"alert_id": alert_id})
            self.assertEqual(status, 200)
        status, payload = self._request("GET", "/api/overview")
        self.assertEqual(payload["alerts"]["unacknowledged"], 0)
        # 无 CSRF 头仍拒绝
        status, _ = self._request(
            "POST", "/api/alerts/ack", csrf=False,
            body={"alert_id": ids[0]})
        self.assertEqual(status, 403)

    # -------------------------------------- v0.4 手机端体验升级
    def test_detail_sheet_quick_grid_skeleton_polling_markers(self):
        status, page = self._request(
            "GET", f"/?token={TOKEN}", token=None)
        self.assertEqual(status, 200)
        for marker in ("detail-sheet", "sheet-mask", "sheet-close",
                       "taskDetail", "queueDetail", "approvalDetail",
                       "data-task-idx", "data-queue-idx",
                       "data-approval-idx", "任务 ID", "写请求审批",
                       "常用任务一键入口", "quick-grid",
                       'data-quick="查看项目结构"',
                       'data-quick="查看系统信息"',
                       "skel", "shimmer", "aria-busy",
                       "POLL_MS", "refreshInFlight", "visibilitychange",
                       "已暂停（页面在后台）", "live-state",
                       "指数退避", "Escape"):
            self.assertIn(marker, page)
        # 快捷入口：对话页 4 + 首页 6 个 data-quick
        self.assertGreaterEqual(page.count("data-quick="), 10)
        # 旧 setInterval 无节流轮询已移除
        self.assertNotIn("setInterval(refresh", page)
        for forbidden in ("http://", "https://", "<link",
                          "@import", "url(http", "url(//"):
            self.assertNotIn(forbidden, page)

    def test_security_headers_unchanged(self):
        conn = http.client.HTTPConnection(
            "127.0.0.1", self.server.port, timeout=30)
        conn.request("GET", f"/?token={TOKEN}")
        response = conn.getresponse()
        response.read()
        headers = {k.lower(): v for k, v in response.getheaders()}
        conn.close()
        self.assertEqual(response.status, 200)
        self.assertEqual(headers["cache-control"], "no-store")
        self.assertEqual(headers["x-content-type-options"], "nosniff")
        self.assertEqual(headers["referrer-policy"], "no-referrer")
        csp = headers["content-security-policy"]
        self.assertIn("default-src 'self'", csp)
        self.assertIn("frame-ancestors 'none'", csp)
        self.assertIn("form-action 'none'", csp)

    def test_overview_task_detail_fields_bounded_and_raw(self):
        from xg_platform.agent_chat import AgentTaskStore
        store = AgentTaskStore(self.data / "agent_state.sqlite3")
        store.record(
            task_id="t-xss", source="chat",
            goal="<script>alert(1)</script>巡检",
            routed_agent="commander", executor_agent="engineering",
            tool_id="project.list_directory", status="completed",
            verdict="PASS", summary="摘" * 900,
            output="<img src=x onerror=alert(1)>" + "出" * 900,
            audit_id="audit-1")
        status, payload = self._request("GET", "/api/overview")
        self.assertEqual(status, 200)
        task = payload["tasks"][0]
        self.assertEqual(task["executor_agent"], "engineering")
        self.assertEqual(task["audit_id"], "audit-1")
        # 摘要/产出预览有界截断（详情抽屉数据源）
        self.assertEqual(len(task["summary"]), 600)
        self.assertEqual(len(task["output_preview"]), 600)
        # JSON 原样返回，页面渲染统一 esc()（结构断言）
        self.assertIn("<script>", task["goal"])
        status, page = self._request(
            "GET", f"/?token={TOKEN}", token=None)
        self.assertIn("esc(t.goal||'任务详情')", page)
        self.assertIn("esc(t.summary)", page)
        self.assertIn("esc(r.diff_preview||'(无 diff)')", page)

    def test_approval_detail_fields_include_created_at(self):
        self._submit_pending()
        status, payload = self._request("GET", "/api/overview")
        self.assertEqual(status, 200)
        request = payload["approvals"]["requests"][0]
        self.assertTrue(request["created_at"])
        self.assertIn("content_sha256", request)
        self.assertIn("diff_preview", request)

    # ----------------------------------------------------------- CLI
    def test_console_cli_help(self):
        result = subprocess.run(
            [sys.executable, str(ROOT / "tools" / "console.py"),
             "--help"],
            capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("127.0.0.1", result.stdout)


if __name__ == "__main__":
    unittest.main()
