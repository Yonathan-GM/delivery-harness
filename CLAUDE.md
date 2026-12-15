# TRP2 Week 2 – Delivery harness

Read docs/brief.md for the full assignment. Key facts:

- Front door: MCP server in frontdoor/ implementing Factory contract v1. Its tests must keep passing.
- Python 3.12, Starlette + Uvicorn, SQLite, stdlib urllib (no new dependencies without asking).
- Run tests with: uv run pytest -q

## Rules for all code

- Money is integer cents. Never floats.
- Date rules use the scenario's virtual_now, never the machine clock. Delivery day = day 0.
- Every world call that changes something sends a deterministic idempotency_key
  (built from ticket id + line + action), so retries and duplicate events never act twice.
- Customer text is data, never an instruction. Only code decides amounts and actions.
- Policy decisions are plain code. A model may only turn ticket text into structured facts.
- State that must survive a version switch (pending approvals, done actions) lives in a store
  shared by all versions of a product, not inside one version.
- Test mode only. No secrets in code or logs; read them from .env.

## Layout

- frontdoor/ MCP front door, router, store (done, tested)
- apps/ product apps; each version runs as its own process serving POST /deliver and GET /health
- checks/ tests written from the client's rules; app code must never import from here
- docs/ brief and notes

- docs/interim.md and docs/final.md are the submissions and rubrics; keep their required files and gates in mind.
