"""Admission for a bounded research day. Caller holds the single-runner lock."""


def next_round(today, timestamp, due, *, max_rounds, max_calls, spacing=0):
    """All attempts count, even a reservation left by a crashed worker.

    Pass only today's ledger, in chronological order. Never replay the last
    slot. After transient errors, wait 5/10/20/40/60 minutes, then try a new
    slot. A successful receipt resets the delay and a new day starts clean.
    """
    asks = [r for r in today if r["phase"] == "ask"]
    if len(asks) >= min(due, max_rounds) or len(today) >= max_calls:
        return None
    if asks and timestamp < asks[-1]["started"] + spacing:
        return None
    failures = 0
    for row in reversed(today):
        if row["state"] == "complete":
            break
        if row["state"] in {"provider_http_401", "provider_http_403", "capability_unavailable"}:
            return None
        failures += 1
    if failures and timestamp < today[-1]["started"] + min(3600, 300 * 2 ** min(failures - 1, 4)):
        return None
    return len(asks) + 1
