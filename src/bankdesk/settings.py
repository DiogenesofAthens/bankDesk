"""Settings from the environment (.env is loaded once, at import).

Secrets (the API key, the SEC contact) live only in .env, never in code or commits.
"""

from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv

REPO_ROOT = Path(__file__).resolve().parents[2]
load_dotenv(REPO_ROOT / ".env")

SECTORS_DIR = REPO_ROOT / "sectors"
CACHE_DIR = Path(os.environ.get("BANKDESK_CACHE_DIR", REPO_ROOT / ".cache"))


def runs_dir() -> Path:
    return Path(os.environ.get("BANKDESK_RUNS_DIR", REPO_ROOT / "runs")).resolve()


class MissingSetting(RuntimeError):
    pass


def sec_user_agent() -> str:
    """The declared SEC User-Agent. Refuses to run without one; never invents one."""
    ua = os.environ.get("SEC_USER_AGENT", "").strip().strip('"')
    if not ua or "@" not in ua or "example.com" in ua:
        raise MissingSetting(
            "SEC_USER_AGENT is not set in .env. SEC requires automated clients to declare a "
            'contact, e.g. SEC_USER_AGENT="bankDesk you@yourdomain.com". No EDGAR request is '
            "made without it."
        )
    return ua


def workspace_id() -> str:
    return os.environ.get("ANTHROPIC_WORKSPACE_ID", "").strip() or "default"
