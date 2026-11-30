# bankDesk

A multi-agent research department built on Anthropic's Managed Agents, with one desk per sector on a shared platform. A lead agent assigns companies to analyst agents, and each analyst drafts a one-page brief. A code checker ties every fact to a public source (SEC XBRL, ClinicalTrials.gov, openFDA) before a brief publishes, and a daily run watches for new filings, trial updates and FDA actions.

The first desk covers biotech. A sector is configuration (a coverage list, data sources, checker rules and a brief template), so adding the second desk, aerospace, tests whether the platform generalizes.

Facts from public sources only. No investment recommendations and no medical advice.

**Status:** in setup (Nov 30, 2026). Code lands here as it's built.
