# bankDesk

A multi-agent research department built on Anthropic's Managed Agents, with one desk per sector on a shared platform. A lead agent assigns companies to analyst agents, and each analyst drafts a one-page brief. A code checker ties every fact to a public source (SEC XBRL, ClinicalTrials.gov, openFDA) before a brief publishes, and a daily run watches for new filings, trial updates and FDA actions.

The first desk covers biotech. A sector is configuration (a coverage list, data sources, checker rules and a brief template), so adding the second desk, aerospace, tests whether the platform generalizes.

Facts from public sources only. No investment recommendations and no medical advice.

**Status:** phase 1 (Dec 2026), the baseline: one analyst agent, one company, plus the checker.

## How a brief gets made

```
                 Managed Agents session (budget-capped)
  ┌──────────────────────────────────────────────────────────────┐
  │  Analyst agent (Sonnet 5.5), sandbox with no internet         │
  │    reads sources via custom tools ──┐      submit_brief ──┐   │
  └─────────────────────────────────────┼─────────────────────┼───┘
                                        ▼                     ▼
  Host (this code)          tools: EDGAR, ClinicalTrials.gov,   checker: re-reads every
                            openFDA through one HTTP layer      cited source, returns a
                            (SEC User-Agent, rate limit,        report; the analyst fixes
                            cache, fetch log)                   and resubmits (3 rounds)
                                                                          │
                                                         passes ──► brief.md published
```

1. **The analyst researches** through custom tools that run here, not in the agent's sandbox. Every request to a public source goes through one HTTP layer, which sends SEC's required User-Agent, stays at half of SEC's 10-requests-per-second limit (across processes), caches responses and logs every fetch as evidence. The sandbox has no internet access.
2. **The analyst writes the brief as data:** sentences with slots (`Cash was {F1} at {F2}.`) plus a list of facts. Each fact names exactly where it came from: an XBRL value in a specific filing, a ClinicalTrials.gov field, a verbatim quote from a filing on sec.gov, an openFDA record, or arithmetic over other facts.
3. **The checker is code, not a model.** It re-reads each source live and compares. A number must equal the XBRL value in the cited filing; a trial phase must match the registry; a quote must appear word for word in the document and must itself state the date or amount; a catalyst date must come from the most recent filing that mentions it; derived numbers are recomputed. Prose may not contain a bare number or date outside a slot, and phrases like "price target" or "promising" fail the brief.
4. **Only a brief where every fact ties publishes.** The renderer fills the slots from the checked values, so the published text can't drift from what was verified.

Every run records its session, cost, tokens, time, tool calls, fetches, each submitted brief and each check report.

## Layout

| Path | What |
|---|---|
| `sectors/<sector>/` | A desk as configuration: `sector.yaml` (sources, models, budgets), `coverage.yaml`, `rules.yaml` (checker rules), `template.yaml` (brief sections), `analyst.md` (desk notes) |
| `src/bankdesk/brief.py` | The brief and fact schema: the contract between analysts, checker and renderer |
| `src/bankdesk/sources/` | Public data clients (EDGAR, ClinicalTrials.gov, openFDA) on one fair-access HTTP layer |
| `src/bankdesk/tools/` | The analyst's tools over those clients |
| `src/bankdesk/checker/` | The checker |
| `src/bankdesk/agents/` | Managed Agents: agent definitions, the session driver, run records |
| `src/bankdesk/render.py` | Brief JSON to Markdown |

## Setup

Python 3.12 with [uv](https://docs.astral.sh/uv/).

```sh
uv sync
cp .env.example .env   # then fill in ANTHROPIC_API_KEY and SEC_USER_AGENT
uv run pytest
```

`SEC_USER_AGENT` must name a real contact (SEC's fair-access policy); nothing calls EDGAR without it.

## Commands

```sh
uv run bankdesk tool                                  # list the analyst tools
uv run bankdesk tool edgar_company --args '{"ticker": "IRON"}'
uv run bankdesk verify-coverage                       # check covered companies against SEC
uv run bankdesk brief IRON --dry-run                  # show the prompt and tools, start nothing
uv run bankdesk brief IRON                            # run one analyst session (costs money; capped)
uv run bankdesk check path/to/brief.json              # check a brief by hand
uv run bankdesk render path/to/brief.json
```
