"""Write deliveries/<run_id>.jsonl from work/frontdoor.sqlite3: one line per deliver call."""
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "work" / "frontdoor.sqlite3"
OUT = ROOT / "deliveries"


def iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="seconds")


def main() -> None:
    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    runs = dict(con.execute("SELECT DISTINCT product_id, run_id FROM orders WHERE run_id != ''"))
    rows = con.execute(
        "SELECT product_id, request_id, kind, virtual_now, payload, status,"
        " served_by_version, summary, received_at, answered_at, repeats"
        " FROM deliveries ORDER BY received_at"
    )
    by_run: dict[str, list[str]] = {}
    for pid, rid, kind, vnow, payload, status, ver, summary, recv, ans, reps in rows:
        run_id = runs.get(pid)
        if not run_id:
            continue
        try:
            ticket_id = (json.loads(payload or "{}") or {}).get("ticket_id")
        except (ValueError, AttributeError):
            ticket_id = None
        by_run.setdefault(run_id, []).append(json.dumps({
            "ticket_id": ticket_id,
            "request_id": rid,
            "product_id": pid,
            "version": ver,
            "kind": kind,
            "outcome": status,
            "summary": summary,
            "virtual_now": vnow,
            "received_at": iso(recv),
            "answered_at": iso(ans),
            "repeats": reps,
        }))
    OUT.mkdir(exist_ok=True)
    for run_id, lines in sorted(by_run.items()):
        (OUT / f"{run_id}.jsonl").write_text("\n".join(lines) + "\n")
        print(f"{run_id}: {len(lines)}")


if __name__ == "__main__":
    main()
