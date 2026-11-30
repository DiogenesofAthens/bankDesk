"""Phase 1 baseline: one analyst, one company, one Managed Agents session.

`bankdesk brief IRON` resolves the company on EDGAR, starts a budget-capped session on the
sector's analyst agent, answers its tool calls from our code, checks every submitted brief
with the checker, lets the analyst fix and resubmit up to the sector's limit, and records the
cost, time and tie rate of the run.
"""

from __future__ import annotations

import json
import threading
import time
from datetime import date, datetime, timezone

import anthropic
from pydantic import ValidationError

from bankdesk.agents.driver import SessionDriver
from bankdesk.agents.prompts import analyst_system_prompt, kickoff_message
from bankdesk.agents.runlog import RunRecord
from bankdesk.agents.setup import analyst_spec, ensure_analyst, ensure_environment
from bankdesk.brief import Brief
from bankdesk.config import Sector, load_sector
from bankdesk.render import render_markdown
from bankdesk.settings import MissingSetting, workspace_id
from bankdesk.sources.http import PublicHTTP
from bankdesk.tools import ToolContext, run_tool, tools_for

MAX_SCHEMA_ERRORS = 5


class AnalystDesk:
    """Host side of one analyst session: runs the tools and gates submissions on the checker."""

    def __init__(self, ctx: ToolContext, sector: Sector, run: RunRecord, ticker: str, cik: int):
        self.ctx, self.sector, self.run = ctx, sector, run
        self.ticker, self.cik = ticker, cik
        self.max_rounds = sector.meta.max_check_rounds
        self.rounds = 0
        self.schema_errors = 0
        self.tie_rates: list[float] = []
        self.passed = False
        self.nudged = False
        self._submit_lock = threading.Lock()

    # Called on a worker thread for every custom tool call.
    def handle(self, name: str, args: dict) -> tuple[str, bool]:
        t0 = time.monotonic()
        if name == "submit_brief":
            text, is_error = self._submit(args)
        else:
            text, is_error = run_tool(self.ctx, name, args)
        self.run.append(
            "tool_calls.jsonl",
            {
                "at": datetime.now(timezone.utc).isoformat(),
                "tool": name,
                "input": args if name != "submit_brief" else {"round": self.rounds},
                "is_error": is_error,
                "result_chars": len(text),
                "seconds": round(time.monotonic() - t0, 2),
                "error": text[:500] if is_error else None,
            },
        )
        return text, is_error

    def _submit(self, args: dict) -> tuple[str, bool]:
        from bankdesk.checker import check_brief, format_report

        with self._submit_lock:
            if self.passed:
                return "The brief already passed and will publish. End your turn.", False
            if self.rounds >= self.max_rounds:
                return "No checked submissions left; this brief will not publish. End your turn with a note on what failed.", True
            try:
                brief = Brief.model_validate(args)
            except ValidationError as e:
                self.schema_errors += 1
                self.run.write_json(f"brief.invalid{self.schema_errors}.json", args)
                errs = [{"where": ".".join(str(p) for p in err["loc"]), "problem": err["msg"]} for err in e.errors()[:40]]
                if self.schema_errors >= MAX_SCHEMA_ERRORS:
                    self.rounds += 1  # repeated malformed submissions start costing rounds
                return json.dumps({"error": "INVALID_BRIEF", "errors": errs}), True
            if brief.cik != self.cik or brief.ticker.upper() != self.ticker or brief.sector != self.sector.key:
                return json.dumps({
                    "error": "WRONG_COMPANY",
                    "detail": f"this session covers {self.ticker} (CIK {self.cik}) on the {self.sector.key} desk",
                }), True

            self.rounds += 1
            n = self.rounds
            self.run.write_json(f"brief.round{n}.json", brief.model_dump(mode="json"))
            report = check_brief(brief, self.sector, edgar=self.ctx.edgar, ctgov=self.ctx.ctgov, openfda=self.ctx.openfda)
            self.run.write_json(f"check.round{n}.json", report.model_dump(mode="json"))
            self.tie_rates.append(report.tie_rate)
            summary = format_report(report)
            if report.passed:
                self.passed = True
                checked = datetime.now(timezone.utc).strftime("%b %-d, %Y")
                self.run.write_text("brief.md", render_markdown(brief, self.sector, checked_at=checked))
                return f"PASSED. Every fact tied; the brief will publish.\n\n{summary}\n\nEnd your turn with your two-sentence note.", False
            left = self.max_rounds - n
            tail = (
                f"\n\n{left} checked submission(s) left. Fix what's named above and resubmit."
                if left
                else "\n\nNo checked submissions left; this brief will not publish. End your turn with a note on what failed."
            )
            return summary + tail, True

    # Called when the session stops for a reason other than waiting on a tool.
    def on_idle(self, reason: str) -> list[dict] | None:
        if reason == "end_turn" and not self.passed and self.rounds < self.max_rounds and not self.nudged:
            self.nudged = True
            left = self.max_rounds - self.rounds
            return [{
                "type": "user.message",
                "content": [{
                    "type": "text",
                    "text": f"The brief hasn't passed the check yet, and you have {left} checked submission(s) left. "
                    "Submit it with submit_brief, fixing any failures first.",
                }],
            }]
        return None


def _usd(amount_minor: str | None) -> float | None:
    return round(int(amount_minor) / 100, 2) if amount_minor else None


def main(args) -> int:
    sector = load_sector(args.sector)
    ticker = args.ticker.upper()
    tools = tools_for(sector.meta.sources)
    budget_usd = args.budget_usd or sector.meta.budgets.analyst_session_usd

    with PublicHTTP() as http:
        ctx = ToolContext(http, sector)
        try:
            cik = ctx.edgar.cik_for_ticker(ticker)
            company = ctx.edgar.submissions(cik)["name"] if cik is not None else None
        except MissingSetting:
            if not args.dry_run:
                raise
            cik, company = 0, f"<{ticker}: SEC lookup skipped, SEC_USER_AGENT not set>"
        if cik is None:
            print(f"{ticker}: not in SEC's ticker map (delisted or acquired?)")
            return 2
        kickoff = kickoff_message(company, ticker, cik, date.today())

        if args.dry_run:
            spec = analyst_spec(sector, tools)
            print(analyst_system_prompt(sector))
            print("\n--- kickoff ---\n" + kickoff)
            print(f"\n--- {len(spec['tools'])} tool entries; spec {len(json.dumps(spec)):,} chars; model {spec['model']} ---")
            for t in spec["tools"]:
                print(f"  {t.get('name', t['type'])}")
            return 0

        client = anthropic.Anthropic()
        env_id = ensure_environment(client)
        agent_id, agent_version = ensure_analyst(client, sector, tools)

        run = RunRecord(sector.key, ticker, kind="analyst")
        session = client.beta.sessions.create(
            agent={"type": "agent", "id": agent_id, "version": agent_version},
            environment_id=env_id,
            title=f"{sector.key} analyst: {ticker} {date.today().isoformat()}",
            budget={"type": "limit", "max_list_cost": {"amount": str(round(budget_usd * 100)), "currency": "USD"}},
            metadata={"project": "bankdesk", "sector": sector.key, "ticker": ticker, "kind": "analyst"},
        )
        print(f"Session {session.id} (agent {agent_id} v{agent_version}, budget ${budget_usd:.2f})")
        print(f"Trace: https://platform.claude.com/workspaces/{workspace_id()}/sessions/{session.id}")
        print(f"Run record: {run.dir}\n")
        run.summary.update(session_id=session.id, agent_id=agent_id, agent_version=agent_version,
                           model=sector.meta.models.analyst, budget_usd=budget_usd, cik=cik, company=company)

        desk = AnalystDesk(ctx, sector, run, ticker, cik)
        driver = SessionDriver(client, session.id, run, on_custom_tool=desk.handle, on_idle=desk.on_idle)
        stop = "error"
        try:
            stop = driver.run_session([{"type": "user.message", "content": [{"type": "text", "text": kickoff}]}])
        finally:
            for f in http.fetch_log:
                run.append("fetches.jsonl", f)
            final = client.beta.sessions.retrieve(session.id)
            u = final.usage
            summary = run.finish(
                stop_reason=stop,
                list_cost_usd=_usd(u.list_cost.amount if u and u.list_cost else None),
                input_tokens=u.input_tokens if u else None,
                output_tokens=u.output_tokens if u else None,
                cache_read_tokens=u.cache_read_input_tokens if u else None,
                cache_write_tokens=(
                    (u.cache_creation.ephemeral_5m_input_tokens or 0) + (u.cache_creation.ephemeral_1h_input_tokens or 0)
                    if u and u.cache_creation else None
                ),
                active_seconds=u.active_seconds if u else None,
                model_requests=driver.model_requests,
                tool_calls=driver.tool_calls,
                fetches=len(http.fetch_log),
                rounds=desk.rounds,
                schema_errors=desk.schema_errors,
                tie_rates=desk.tie_rates,
                first_tie_rate=desk.tie_rates[0] if desk.tie_rates else None,
                final_tie_rate=desk.tie_rates[-1] if desk.tie_rates else None,
                passed=desk.passed,
                session_errors=driver.errors,
            )
        print(
            f"\n{'PASSED' if desk.passed else 'DID NOT PASS'}: {desk.rounds} round(s), tie rates {desk.tie_rates}, "
            f"cost ${summary.get('list_cost_usd')}, {summary['wall_seconds']}s wall, stop: {stop}"
        )
        if desk.passed:
            print(f"Brief: {run.dir / 'brief.md'}")
        return 0 if desk.passed else 1
