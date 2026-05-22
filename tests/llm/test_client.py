"""Tests for `thabrew.llm.client.LLMClient`.

Cover:
  - pricing table: lookup + strict error.
  - cost math: sonnet + haiku token math.
  - budget classification at each band boundary.
  - happy-path call: writes audit row, returns parsed args.
  - model routing: primary -> fallback at 1x budget.
  - halt: raises LLMScannerHalted at >= 2x budget, no audit row written.
  - alert: fires once per UTC day on threshold crossing, never spams.
  - daily-spend SQL window: only counts today's UTC rows.
  - defensive guards: missing tool_use block, missing tool fields.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select

from thabrew.llm.client import (
    BudgetState,
    LLMClient,
    LLMResult,
    LLMScannerHalted,
    _compute_cost_usd,
    _hash_request,
    pricing_for_model,
)
from thabrew.storage.models import LLMCall

# ────────────────────────────────────────────────────────────────────────────
# Fakes
# ────────────────────────────────────────────────────────────────────────────


@dataclass
class _FakeUsage:
    input_tokens: int
    output_tokens: int


@dataclass
class _FakeToolUseBlock:
    type: str
    name: str
    input: dict[str, Any]
    id: str = "tu_test_1"


@dataclass
class _FakeResponse:
    content: list[Any]
    usage: _FakeUsage
    stop_reason: str = "tool_use"


class _FakeMessages:
    """Records calls + returns canned responses."""

    def __init__(
        self,
        responses: list[_FakeResponse] | None = None,
    ) -> None:
        self.calls: list[dict[str, Any]] = []
        self._responses = list(responses or [])

    def append_response(self, resp: _FakeResponse) -> None:
        self._responses.append(resp)

    async def create(self, **kwargs: Any) -> _FakeResponse:
        self.calls.append(dict(kwargs))
        if not self._responses:
            raise AssertionError(
                "FakeMessages.create called with no canned responses queued"
            )
        return self._responses.pop(0)


class _FakeAnthropicClient:
    def __init__(self, messages: _FakeMessages) -> None:
        self.messages = messages


def _make_fake_response(
    *,
    args: dict[str, Any] | None = None,
    input_tokens: int = 1000,
    output_tokens: int = 500,
    tool_name: str = "propose_trades",
) -> _FakeResponse:
    return _FakeResponse(
        content=[
            _FakeToolUseBlock(
                type="tool_use",
                name=tool_name,
                input=args if args is not None else {"proposals": []},
            )
        ],
        usage=_FakeUsage(input_tokens=input_tokens, output_tokens=output_tokens),
        stop_reason="tool_use",
    )


def _make_tool(name: str = "propose_trades") -> dict[str, Any]:
    return {
        "name": name,
        "description": "Emit structured trade proposals.",
        "input_schema": {
            "type": "object",
            "properties": {"proposals": {"type": "array"}},
            "required": ["proposals"],
        },
    }


def _make_client(
    *,
    session_factory,
    fake_messages: _FakeMessages,
    daily_budget_usd: float = 5.0,
    alert_threshold_pct: float = 0.80,
    halt_threshold_multiplier: float = 2.0,
    time_provider=None,
    alert=None,
    primary_model: str = "claude-sonnet-4-6",
    fallback_model: str = "claude-haiku-4-5",
) -> LLMClient:
    factory = lambda: _FakeAnthropicClient(fake_messages)  # noqa: E731
    return LLMClient(
        api_key="test-key",
        session_factory=session_factory,
        primary_model=primary_model,
        fallback_model=fallback_model,
        daily_budget_usd=daily_budget_usd,
        alert_threshold_pct=alert_threshold_pct,
        halt_threshold_multiplier=halt_threshold_multiplier,
        client_factory=factory,
        time_provider=time_provider,
        alert=alert,
    )


# ────────────────────────────────────────────────────────────────────────────
# Pricing + cost math
# ────────────────────────────────────────────────────────────────────────────


class TestPricing:
    def test_sonnet_lookup(self) -> None:
        assert pricing_for_model("claude-sonnet-4-6") == (3.0, 15.0)

    def test_haiku_lookup(self) -> None:
        assert pricing_for_model("claude-haiku-4-5") == (1.0, 5.0)

    def test_haiku_dated_lookup(self) -> None:
        assert pricing_for_model("claude-haiku-4-5-20251001") == (1.0, 5.0)

    def test_unknown_model_raises(self) -> None:
        with pytest.raises(KeyError, match="no pricing entry"):
            pricing_for_model("claude-future-7-9")

    def test_cost_math_sonnet(self) -> None:
        # 1M in + 500k out at $3 / $15 = $3 + $7.5 = $10.50
        cost = _compute_cost_usd("claude-sonnet-4-6", 1_000_000, 500_000)
        assert cost == pytest.approx(10.50)

    def test_cost_math_haiku(self) -> None:
        # 1000 in + 500 out at $1 / $5 per MTok
        cost = _compute_cost_usd("claude-haiku-4-5", 1000, 500)
        expected = 1000 / 1_000_000 * 1.0 + 500 / 1_000_000 * 5.0
        assert cost == pytest.approx(expected)


# ────────────────────────────────────────────────────────────────────────────
# Construction guards
# ────────────────────────────────────────────────────────────────────────────


class TestConstruction:
    def test_zero_budget_rejected(self, session_factory) -> None:
        with pytest.raises(ValueError, match="daily_budget_usd"):
            _make_client(
                session_factory=session_factory,
                fake_messages=_FakeMessages(),
                daily_budget_usd=0.0,
            )

    def test_alert_threshold_out_of_range(self, session_factory) -> None:
        with pytest.raises(ValueError, match="alert_threshold_pct"):
            _make_client(
                session_factory=session_factory,
                fake_messages=_FakeMessages(),
                alert_threshold_pct=1.5,
            )

    def test_halt_multiplier_too_low(self, session_factory) -> None:
        with pytest.raises(ValueError, match="halt_threshold_multiplier"):
            _make_client(
                session_factory=session_factory,
                fake_messages=_FakeMessages(),
                halt_threshold_multiplier=0.9,
            )

    def test_unknown_primary_model_raises(self, session_factory) -> None:
        with pytest.raises(KeyError, match="no pricing entry"):
            LLMClient(
                api_key="x",
                session_factory=session_factory,
                primary_model="not-a-model",
                fallback_model="claude-haiku-4-5",
                daily_budget_usd=5.0,
                client_factory=lambda: None,
            )


# ────────────────────────────────────────────────────────────────────────────
# Happy path
# ────────────────────────────────────────────────────────────────────────────


class TestHappyPath:
    async def test_call_returns_parsed_args(self, session_factory) -> None:
        msgs = _FakeMessages(
            [_make_fake_response(args={"proposals": [{"venue": "hyperliquid"}]})]
        )
        client = _make_client(
            session_factory=session_factory, fake_messages=msgs,
        )
        result = await client.call(
            system_prompt="you are an analyst",
            user_content="here are items",
            tool=_make_tool(),
        )
        assert isinstance(result, LLMResult)
        assert result.args == {"proposals": [{"venue": "hyperliquid"}]}
        assert result.model_used == "claude-sonnet-4-6"
        assert result.input_tokens == 1000
        assert result.output_tokens == 500
        # 1000 in @ $3/MTok + 500 out @ $15/MTok = 0.003 + 0.0075 = 0.0105
        assert result.cost_usd == pytest.approx(0.0105)
        assert result.budget_state_at_call == BudgetState.HEALTHY
        assert result.llm_call_id

    async def test_call_writes_audit_row(self, session_factory) -> None:
        msgs = _FakeMessages([_make_fake_response()])
        client = _make_client(
            session_factory=session_factory, fake_messages=msgs,
        )
        await client.call(
            system_prompt="sys", user_content="usr",
            tool=_make_tool(), purpose="event_analysis",
        )
        async with session_factory() as session:
            rows = list((await session.execute(select(LLMCall))).scalars().all())
        assert len(rows) == 1
        row = rows[0]
        assert row.model == "claude-sonnet-4-6"
        assert row.purpose == "event_analysis"
        assert row.input_tokens == 1000
        assert row.output_tokens == 500
        assert row.cost_usd == pytest.approx(0.0105)
        # request_hash should be deterministic for the same inputs.
        assert row.request_hash == _hash_request("sys", "usr", "propose_trades")

    async def test_call_records_call_args(self, session_factory) -> None:
        """The SDK call should include tool_choice forcing the tool."""
        msgs = _FakeMessages([_make_fake_response()])
        client = _make_client(
            session_factory=session_factory, fake_messages=msgs,
        )
        await client.call(
            system_prompt="sys", user_content="usr", tool=_make_tool(),
        )
        assert len(msgs.calls) == 1
        call = msgs.calls[0]
        assert call["tool_choice"] == {"type": "tool", "name": "propose_trades"}
        assert call["model"] == "claude-sonnet-4-6"
        assert call["system"] == "sys"
        assert call["messages"] == [{"role": "user", "content": "usr"}]


# ────────────────────────────────────────────────────────────────────────────
# Budget routing
# ────────────────────────────────────────────────────────────────────────────


async def _seed_llm_call(session_factory, *, cost_usd: float, when: datetime) -> None:
    """Pre-populate llm_calls so the next .call() sees this spend in its
    daily-window query."""
    async with session_factory() as session:
        session.add(
            LLMCall(
                id=str(uuid.uuid4()),
                timestamp=when,
                model="claude-sonnet-4-6",
                purpose="seed",
                input_tokens=0,
                output_tokens=0,
                cost_usd=cost_usd,
                latency_ms=0,
                request_hash="seed",
                response={},
            )
        )
        await session.commit()


class TestBudgetRouting:
    async def test_under_budget_uses_primary_model(self, session_factory) -> None:
        # No prior spend -> HEALTHY -> primary.
        msgs = _FakeMessages([_make_fake_response()])
        client = _make_client(
            session_factory=session_factory, fake_messages=msgs,
            daily_budget_usd=5.0,
        )
        result = await client.call(
            system_prompt="s", user_content="u", tool=_make_tool(),
        )
        assert result.model_used == "claude-sonnet-4-6"
        assert result.budget_state_at_call == BudgetState.HEALTHY

    async def test_approaching_band_still_uses_primary(self, session_factory) -> None:
        # 80% of $5 = $4. Seed $4.50 spent -> APPROACHING but still under
        # 1x cap -> primary.
        now = datetime.now(UTC)
        await _seed_llm_call(session_factory, cost_usd=4.50, when=now)
        msgs = _FakeMessages([_make_fake_response()])
        client = _make_client(
            session_factory=session_factory, fake_messages=msgs,
            daily_budget_usd=5.0,
        )
        result = await client.call(
            system_prompt="s", user_content="u", tool=_make_tool(),
        )
        assert result.model_used == "claude-sonnet-4-6"
        assert result.budget_state_at_call == BudgetState.APPROACHING

    async def test_over_budget_falls_back_to_haiku(self, session_factory) -> None:
        # Seed $5.50 (>= 1x, < 2x) -> OVER -> Haiku.
        now = datetime.now(UTC)
        await _seed_llm_call(session_factory, cost_usd=5.50, when=now)
        msgs = _FakeMessages([_make_fake_response()])
        client = _make_client(
            session_factory=session_factory, fake_messages=msgs,
            daily_budget_usd=5.0,
        )
        result = await client.call(
            system_prompt="s", user_content="u", tool=_make_tool(),
        )
        assert result.model_used == "claude-haiku-4-5"
        assert result.budget_state_at_call == BudgetState.OVER

    async def test_halt_threshold_raises(self, session_factory) -> None:
        # Seed $10 (= 2x of $5) -> HALTED.
        now = datetime.now(UTC)
        await _seed_llm_call(session_factory, cost_usd=10.0, when=now)
        msgs = _FakeMessages()  # no responses queued — must not be called
        client = _make_client(
            session_factory=session_factory, fake_messages=msgs,
            daily_budget_usd=5.0,
        )
        with pytest.raises(LLMScannerHalted) as exc:
            await client.call(
                system_prompt="s", user_content="u", tool=_make_tool(),
            )
        assert exc.value.budget_usd == 5.0
        assert exc.value.multiplier == 2.0
        # SDK was not called.
        assert msgs.calls == []
        # No audit row written for the halted call.
        async with session_factory() as session:
            rows = list((await session.execute(select(LLMCall))).scalars().all())
        # Only the seed row.
        assert len(rows) == 1
        assert rows[0].purpose == "seed"

    async def test_model_override_forces_haiku_when_healthy(
        self, session_factory
    ) -> None:
        # HEALTHY would pick Sonnet, but the triage gate forces Haiku.
        msgs = _FakeMessages([_make_fake_response(tool_name="select_tradeable")])
        client = _make_client(
            session_factory=session_factory, fake_messages=msgs,
            daily_budget_usd=5.0,
        )
        result = await client.call(
            system_prompt="s", user_content="u",
            tool=_make_tool("select_tradeable"),
            purpose="triage",
            model_override="claude-haiku-4-5",
        )
        assert result.model_used == "claude-haiku-4-5"
        # Budget *state* is still reported truthfully (HEALTHY) even though
        # the model was overridden.
        assert result.budget_state_at_call == BudgetState.HEALTHY
        assert msgs.calls[0]["model"] == "claude-haiku-4-5"

    async def test_model_override_still_halts_at_2x(self, session_factory) -> None:
        # Even with an override, the hard halt wins — no call is made.
        await _seed_llm_call(session_factory, cost_usd=10.0, when=datetime.now(UTC))
        msgs = _FakeMessages()  # must not be called
        client = _make_client(
            session_factory=session_factory, fake_messages=msgs,
            daily_budget_usd=5.0,
        )
        with pytest.raises(LLMScannerHalted):
            await client.call(
                system_prompt="s", user_content="u", tool=_make_tool(),
                model_override="claude-haiku-4-5",
            )
        assert msgs.calls == []

    async def test_model_override_unknown_model_raises(
        self, session_factory
    ) -> None:
        msgs = _FakeMessages()  # must not be called — validation precedes it
        client = _make_client(
            session_factory=session_factory, fake_messages=msgs,
            daily_budget_usd=5.0,
        )
        with pytest.raises(KeyError, match="no pricing entry"):
            await client.call(
                system_prompt="s", user_content="u", tool=_make_tool(),
                model_override="claude-not-real-9",
            )
        assert msgs.calls == []


# ────────────────────────────────────────────────────────────────────────────
# Daily-spend window
# ────────────────────────────────────────────────────────────────────────────


class TestDailySpendWindow:
    async def test_yesterday_does_not_count_toward_today(self, session_factory) -> None:
        # Seed an expensive yesterday's row + today's small row.
        now = datetime.now(UTC)
        yesterday = now - timedelta(days=1)
        await _seed_llm_call(session_factory, cost_usd=99.0, when=yesterday)
        await _seed_llm_call(session_factory, cost_usd=0.10, when=now)

        msgs = _FakeMessages([_make_fake_response()])
        client = _make_client(
            session_factory=session_factory, fake_messages=msgs,
            daily_budget_usd=5.0,
        )
        # Today's spend is $0.10 -> well under the budget, primary model.
        spend = await client.daily_spend_usd()
        assert spend == pytest.approx(0.10)
        result = await client.call(
            system_prompt="s", user_content="u", tool=_make_tool(),
        )
        assert result.budget_state_at_call == BudgetState.HEALTHY
        assert result.model_used == "claude-sonnet-4-6"

    async def test_call_uses_injected_time_provider(self, session_factory) -> None:
        """The 'now' passed in determines which UTC day's spend is summed.
        Pin time to a fixed instant so the test is deterministic."""
        fixed_now = datetime(2026, 6, 1, 14, 30, 0, tzinfo=UTC)
        # Seed a row for May 31 — should not count toward June 1.
        await _seed_llm_call(
            session_factory,
            cost_usd=99.0,
            when=fixed_now - timedelta(days=1),
        )
        msgs = _FakeMessages([_make_fake_response()])
        client = _make_client(
            session_factory=session_factory, fake_messages=msgs,
            daily_budget_usd=5.0,
            time_provider=lambda: fixed_now,
        )
        result = await client.call(
            system_prompt="s", user_content="u", tool=_make_tool(),
        )
        assert result.budget_state_at_call == BudgetState.HEALTHY


# ────────────────────────────────────────────────────────────────────────────
# Alert behaviour
# ────────────────────────────────────────────────────────────────────────────


class TestAlerts:
    async def test_alert_fires_when_threshold_crossed_upward(
        self, session_factory,
    ) -> None:
        """Seed $3.99 (just under 80% of $5 = $4); next call costs ~$0.0105
        which pushes us over $4 -> alert fires."""
        now = datetime.now(UTC)
        await _seed_llm_call(session_factory, cost_usd=3.99, when=now)
        fired: list[tuple[str, dict]] = []

        async def alert(event: str, payload: dict) -> None:
            fired.append((event, payload))

        msgs = _FakeMessages([_make_fake_response()])
        client = _make_client(
            session_factory=session_factory, fake_messages=msgs,
            daily_budget_usd=5.0, alert=alert,
        )
        await client.call(
            system_prompt="s", user_content="u", tool=_make_tool(),
        )
        assert len(fired) == 1
        event, payload = fired[0]
        assert event == "llm_budget_approaching"
        assert payload["budget_usd"] == 5.0
        assert payload["threshold_pct"] == 0.80
        assert payload["spent_usd"] >= 4.0

    async def test_alert_idempotent_same_day(self, session_factory) -> None:
        """Two threshold-crossing calls on the same day fire only one alert.

        First call crosses $4 -> alert. Second call also exceeds $4 because
        spend keeps climbing, but the per-day latch suppresses a second
        alert."""
        now = datetime.now(UTC)
        await _seed_llm_call(session_factory, cost_usd=3.99, when=now)
        fired: list[tuple[str, dict]] = []

        async def alert(event: str, payload: dict) -> None:
            fired.append((event, payload))

        msgs = _FakeMessages(
            [_make_fake_response(), _make_fake_response()]
        )
        client = _make_client(
            session_factory=session_factory, fake_messages=msgs,
            daily_budget_usd=5.0, alert=alert,
        )
        await client.call(system_prompt="s", user_content="u", tool=_make_tool())
        await client.call(system_prompt="s", user_content="u", tool=_make_tool())
        assert len(fired) == 1

    async def test_alert_does_not_fire_below_threshold(self, session_factory) -> None:
        fired: list[tuple[str, dict]] = []

        async def alert(event: str, payload: dict) -> None:
            fired.append((event, payload))

        msgs = _FakeMessages([_make_fake_response()])
        client = _make_client(
            session_factory=session_factory, fake_messages=msgs,
            daily_budget_usd=5.0, alert=alert,
        )
        # No prior spend, single small call -> well below 80% threshold.
        await client.call(system_prompt="s", user_content="u", tool=_make_tool())
        assert fired == []


# ────────────────────────────────────────────────────────────────────────────
# Defensive guards
# ────────────────────────────────────────────────────────────────────────────


class TestDefensiveGuards:
    async def test_missing_tool_name_rejected(self, session_factory) -> None:
        msgs = _FakeMessages()
        client = _make_client(session_factory=session_factory, fake_messages=msgs)
        with pytest.raises(ValueError, match="name"):
            await client.call(
                system_prompt="s", user_content="u",
                tool={"input_schema": {}},
            )

    async def test_missing_input_schema_rejected(self, session_factory) -> None:
        msgs = _FakeMessages()
        client = _make_client(session_factory=session_factory, fake_messages=msgs)
        with pytest.raises(ValueError, match="input_schema"):
            await client.call(
                system_prompt="s", user_content="u",
                tool={"name": "x"},
            )

    async def test_no_tool_use_block_raises(self, session_factory) -> None:
        """Defensive — even though forced tool_choice should make this
        impossible, we guard against SDK schema drift."""
        bad_response = _FakeResponse(
            content=[],
            usage=_FakeUsage(input_tokens=10, output_tokens=10),
            stop_reason="end_turn",
        )
        msgs = _FakeMessages([bad_response])
        client = _make_client(session_factory=session_factory, fake_messages=msgs)
        with pytest.raises(ValueError, match="stop_reason"):
            await client.call(
                system_prompt="s", user_content="u", tool=_make_tool(),
            )

    async def test_tool_use_stop_reason_but_no_block_raises(
        self, session_factory,
    ) -> None:
        """If stop_reason claims tool_use but content has no tool_use
        block, we surface a clear error."""
        bad_response = _FakeResponse(
            content=[],  # empty
            usage=_FakeUsage(input_tokens=10, output_tokens=10),
            stop_reason="tool_use",  # claims tool_use
        )
        msgs = _FakeMessages([bad_response])
        client = _make_client(session_factory=session_factory, fake_messages=msgs)
        with pytest.raises(ValueError, match="no tool_use block"):
            await client.call(
                system_prompt="s", user_content="u", tool=_make_tool(),
            )
