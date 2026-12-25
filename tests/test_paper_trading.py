import json
import tempfile
import unittest
import uuid
from pathlib import Path

from xg_platform.agent_runtime import AgentRuntime
from xg_platform.paper_trading import (
    MovingAverageCross, PaperAccount, PendingOrder, RiskLimits,
    RiskRejectedError, generate_sample_candles, paper_trade, run_backtest,
)
from xg_platform.readonly_agent_loop import (
    ReadOnlyAgentLoop, create_offline_readonly_tool_gateway,
)
from xg_platform.tool_gateway import ToolSpec

ROOT = Path(__file__).resolve().parents[1]
SYMBOL = "BTC-USDT-SWAP"


def account(**kwargs):
    acc = PaperAccount(initial_cash=10_000.0, **kwargs)
    acc.on_price(SYMBOL, 50_000.0)
    return acc


class MatchingTests(unittest.TestCase):
    def test_market_fill_slippage_and_fee(self):
        acc = account()
        fill = acc.place_order(symbol=SYMBOL, side="buy", qty=0.1,
                               leverage=5)
        self.assertAlmostEqual(fill.price, 50_010.0)   # +2bps slippage
        self.assertAlmostEqual(fill.fee, 0.1 * 50_010 * 0.0005)
        self.assertAlmostEqual(acc.fees_paid, fill.fee)
        pos = acc.positions[SYMBOL]
        self.assertAlmostEqual(pos.qty, 0.1)
        self.assertAlmostEqual(acc.used_margin(), 1_000.0)

    def test_close_realizes_pnl(self):
        acc = account()
        acc.place_order(symbol=SYMBOL, side="buy", qty=0.1, leverage=5)
        acc.on_price(SYMBOL, 51_000.0)
        fill = acc.close_position(SYMBOL)
        self.assertGreater(fill.realized_pnl, 90)
        self.assertNotIn(SYMBOL, acc.positions)
        self.assertEqual(len(acc.closed_trades), 1)

    def test_short_position_and_liquidation_price(self):
        acc = account()
        acc.place_order(symbol=SYMBOL, side="sell", qty=0.1, leverage=10)
        pos = acc.positions[SYMBOL]
        self.assertLess(pos.qty, 0)
        self.assertGreater(pos.liquidation_price(0.005), 50_000)
        acc.on_price(SYMBOL, 49_000.0)
        self.assertGreater(pos.unrealized(49_000.0), 0)

    def test_limit_order_pending_then_fills_at_limit(self):
        acc = account()
        outcome = acc.place_order(symbol=SYMBOL, side="buy", qty=0.1,
                                  order_type="limit", price=49_000.0)
        self.assertIsInstance(outcome, PendingOrder)
        fills = acc.on_price(SYMBOL, 48_900.0)
        self.assertEqual(len(fills), 1)
        self.assertAlmostEqual(fills[0].price, 49_000.0)  # maker, no slip
        self.assertAlmostEqual(fills[0].fee, 0.1 * 49_000 * 0.0002)

    def test_stop_loss_and_take_profit_trigger(self):
        acc = account()
        acc.place_order(symbol=SYMBOL, side="buy", qty=0.1)
        acc.place_order(symbol=SYMBOL, side="sell", qty=0.1,
                        order_type="stop_loss", price=49_000.0,
                        reduce_only=True)
        fills = acc.on_price(SYMBOL, 48_950.0)
        self.assertEqual(len(fills), 1)
        self.assertNotIn(SYMBOL, acc.positions)

        acc2 = account()
        acc2.place_order(symbol=SYMBOL, side="buy", qty=0.1)
        acc2.place_order(symbol=SYMBOL, side="sell", qty=0.1,
                         order_type="take_profit", price=51_000.0,
                         reduce_only=True)
        fills = acc2.on_price(SYMBOL, 51_050.0)
        self.assertEqual(len(fills), 1)
        self.assertGreater(fills[0].realized_pnl, 0)

    def test_liquidation_force_closes(self):
        acc = account()
        acc.place_order(symbol=SYMBOL, side="buy", qty=0.1, leverage=20)
        liq = acc.positions[SYMBOL].liquidation_price(0.005)
        fills = acc.on_price(SYMBOL, liq - 1)
        self.assertTrue(fills)
        self.assertNotIn(SYMBOL, acc.positions)
        self.assertTrue(any(e["event"] == "liquidation"
                            for e in acc.audit))


class RiskTests(unittest.TestCase):
    def test_leverage_cap_rejected_and_audited(self):
        acc = account()
        with self.assertRaises(RiskRejectedError):
            acc.place_order(symbol=SYMBOL, side="buy", qty=0.1,
                            leverage=100)
        self.assertTrue(any(e["event"] == "risk_rejected"
                            for e in acc.audit))

    def test_single_and_total_notional_caps(self):
        acc = account(limits=RiskLimits(max_order_notional=1_000,
                                        max_total_notional=1_500))
        with self.assertRaises(RiskRejectedError):
            acc.place_order(symbol=SYMBOL, side="buy", qty=0.1)
        acc.place_order(symbol=SYMBOL, side="buy", qty=0.02)
        with self.assertRaises(RiskRejectedError):
            acc.place_order(symbol=SYMBOL, side="buy", qty=0.02)

    def test_insufficient_margin_rejected(self):
        acc = account(limits=RiskLimits(max_order_notional=1_000_000,
                                        max_total_notional=1_000_000))
        with self.assertRaises(RiskRejectedError):
            acc.place_order(symbol=SYMBOL, side="buy", qty=1.0,
                            leverage=1)

    def test_daily_loss_circuit_breaker_blocks_opening_allows_close(self):
        acc = account(limits=RiskLimits(max_daily_loss=100))
        acc.place_order(symbol=SYMBOL, side="buy", qty=0.1, leverage=5)
        acc.on_price(SYMBOL, 48_000.0)  # ~-200 unrealized
        self.assertTrue(acc.circuit_open())
        with self.assertRaises(RiskRejectedError):
            acc.place_order(symbol=SYMBOL, side="buy", qty=0.01)
        acc.close_position(SYMBOL)  # reducing always allowed
        acc.new_day("2026-12-26")
        self.assertFalse(acc.circuit_open())

    def test_kill_switch_api_and_file(self):
        acc = account()
        acc.engage_kill_switch()
        with self.assertRaises(RiskRejectedError):
            acc.place_order(symbol=SYMBOL, side="buy", qty=0.01)
        acc.release_kill_switch()
        acc.place_order(symbol=SYMBOL, side="buy", qty=0.01)
        with tempfile.TemporaryDirectory() as td:
            flag = Path(td) / "KILL"
            acc2 = account(kill_switch_file=flag)
            flag.write_text("stop", encoding="utf-8")
            self.assertTrue(acc2.kill_active())
            with self.assertRaises(RiskRejectedError):
                acc2.place_order(symbol=SYMBOL, side="buy", qty=0.01)

    def test_invalid_inputs_rejected(self):
        acc = account()
        for kwargs in ({"symbol": "../etc", "side": "buy", "qty": 0.1},
                       {"symbol": SYMBOL, "side": "hold", "qty": 0.1},
                       {"symbol": SYMBOL, "side": "buy", "qty": -1},
                       {"symbol": "ETH-USDT-SWAP", "side": "buy",
                        "qty": 0.1}):  # no mark price
            with self.assertRaises(RiskRejectedError, msg=str(kwargs)):
                acc.place_order(**kwargs)

    def test_persistence_roundtrip(self):
        acc = account()
        acc.place_order(symbol=SYMBOL, side="buy", qty=0.1, leverage=5)
        restored = PaperAccount.from_dict(acc.to_dict())
        self.assertAlmostEqual(restored.equity(), acc.equity())
        self.assertIn(SYMBOL, restored.positions)
        self.assertEqual(len(restored.audit), len(acc.audit))


class BacktestTests(unittest.TestCase):
    def test_sample_candles_deterministic(self):
        a = generate_sample_candles(count=50, seed=7)
        b = generate_sample_candles(count=50, seed=7)
        self.assertEqual(a, b)
        self.assertNotEqual(a, generate_sample_candles(count=50, seed=8))

    def test_backtest_report_deterministic(self):
        candles = generate_sample_candles()
        first = run_backtest(MovingAverageCross(), candles)
        second = run_backtest(MovingAverageCross(), candles)
        self.assertEqual(first, second)
        self.assertTrue(first["simulated"])
        self.assertGreater(first["trades"], 0)
        self.assertGreaterEqual(first["max_drawdown_pct"], 0)
        self.assertTrue(0 <= first["win_rate_pct"] <= 100)
        self.assertGreater(first["fees_paid"], 0)

    def test_no_real_order_path_in_module(self):
        source = (ROOT / "src/xg_platform/paper_trading.py").read_text(
            encoding="utf-8")
        for forbidden in ("okx_readonly", "urllib", "requests", "socket",
                          "http.client", "/api/v5/trade"):
            self.assertNotIn(forbidden, source)


class LoopIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        td = Path(self.temp.name)
        registry = td / "agents.json"
        registry.write_text(json.dumps({"schema_version": 1, "agents": [
            {"id": "commander", "name": "总指挥", "enabled": True,
             "mode": "orchestrator", "permissions": ["task.route"]},
            {"id": "safety_supervisor", "name": "安全监督", "enabled": True,
             "mode": "policy", "permissions": ["task.review"]},
            {"id": "quant_research", "name": "量化研究", "enabled": True,
             "mode": "specialist",
             "permissions": ["research.quant", "paper.trade"]},
            {"id": "engineering", "name": "研发工程", "enabled": True,
             "mode": "specialist", "permissions": ["project.read"]},
        ]}), encoding="utf-8")
        self.runtime = AgentRuntime(registry)
        self.audit = td / "audit.sqlite3"
        self.account_name = f"test-{uuid.uuid4().hex[:12]}"
        self.addCleanup(self._cleanup_state)

    def _cleanup_state(self):
        state = ROOT / "data" / "paper_trading" / f"{self.account_name}.json"
        state.unlink(missing_ok=True)

    def _loop(self, *, gateway_enabled, loop_enabled):
        gateway = create_offline_readonly_tool_gateway(
            audit_database=self.audit, agents=self.runtime.agents,
            enable_paper_trading=gateway_enabled)
        return ReadOnlyAgentLoop(
            agent_runtime=self.runtime, tool_gateway=gateway,
            enable_paper_trading=loop_enabled)

    def _run(self, loop, agent="quant_research", **arguments):
        arguments.setdefault("account", self.account_name)
        return loop.run(agent_id=agent, task_id="t", goal="模拟交易",
                        tool_id="paper.trade", arguments=arguments)

    def test_disabled_by_default_at_both_layers(self):
        result = self._run(self._loop(gateway_enabled=False,
                                      loop_enabled=False),
                           action="status")
        self.assertEqual(result.status, "blocked_paper_not_enabled")
        self.assertFalse(result.execution_started)
        result = self._run(self._loop(gateway_enabled=True,
                                      loop_enabled=False),
                           action="status")
        self.assertEqual(result.status, "blocked_paper_not_enabled")
        result = self._run(self._loop(gateway_enabled=False,
                                      loop_enabled=True),
                           action="status")
        self.assertEqual(result.status, "blocked_tool_not_readonly")

    def test_enabled_order_flows_through_ticket_and_audit(self):
        loop = self._loop(gateway_enabled=True, loop_enabled=True)
        result = self._run(loop, action="place_order", symbol=SYMBOL,
                           side="buy", qty="0.1", price="50000",
                           leverage="5")
        self.assertEqual(result.status, "completed")
        self.assertIsNotNone(result.audit_id)
        payload = json.loads(result.output)
        self.assertTrue(payload["status"]["simulated"])
        self.assertEqual(len(payload["status"]["positions"]), 1)
        result = self._run(loop, action="close", symbol=SYMBOL,
                           price="51000")
        payload = json.loads(result.output)
        self.assertGreater(payload["fill"]["realized_pnl"], 0)

    def test_agent_without_capability_denied(self):
        loop = self._loop(gateway_enabled=True, loop_enabled=True)
        result = self._run(loop, agent="engineering", action="status")
        self.assertNotEqual(result.status, "completed")
        self.assertFalse(result.execution_started)

    def test_simulated_risk_reserved_for_paper_tools(self):
        with self.assertRaises(ValueError):
            ToolSpec("project.write", "x", "project.write", "simulated", {})
        with self.assertRaises(ValueError):
            ToolSpec("paper.trade", "x", "project.write", "simulated", {})
        with self.assertRaises(ValueError):
            ToolSpec("paper.trade", "x", "paper.trade", "high", {})

    def test_handler_backtest_and_risk_rejection_persist_audit(self):
        report = json.loads(paper_trade({"action": "backtest"}))
        self.assertTrue(report["simulated"])
        self.assertGreater(report["trades"], 0)
        rejected = json.loads(paper_trade({
            "action": "place_order", "account": self.account_name,
            "symbol": SYMBOL, "side": "buy", "qty": "0.1",
            "price": "50000", "leverage": "100"}))
        self.assertEqual(rejected["status"], "risk_rejected")
        state = json.loads((ROOT / "data" / "paper_trading"
                            / f"{self.account_name}.json").read_text(
                                encoding="utf-8"))
        self.assertTrue(any(e["event"] == "risk_rejected"
                            for e in state["audit"]))
        with self.assertRaises(ValueError):
            paper_trade({"action": "status", "account": "../escape"})


if __name__ == "__main__":
    unittest.main()
