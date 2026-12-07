"""Replay past calls' turns through the decision model's current questions (framework open items O1/O2).

Reads the turns of each trace from local Phoenix, rebuilds what the decision model was sent (the agent's last words
and the caller's words), asks the configured model (DECISION_PROVIDER, from .env) again, and prints the answer
recorded on the call next to today's answer and the request time.

    python -m scripts.replay_decisions <trace_id> [<trace_id> ...]

Sends one request per turn to the decision model (TypeSafe or Cloudflare).
"""
from __future__ import annotations

import asyncio
import json
import sys
import time
import urllib.request

from src.config import config
from src.decision import policy
from src.decision.client import build_client

PHOENIX = "http://localhost:6006/v1/projects/default/spans"
GREETING = "Hello. I am the scheduling assistant. How can I help you today?"


def _turns(trace_id: str) -> list[dict]:
    with urllib.request.urlopen(f"{PHOENIX}?trace_id={trace_id}&limit=500") as resp:
        spans = json.load(resp)["data"]
    turns = sorted((s for s in spans if s["name"] == "turn"), key=lambda s: s["start_time"])
    return [s["attributes"] for s in turns]


def _flat(attrs: dict, prefix: str = "") -> dict:
    out = {}
    for k, v in attrs.items():
        key = f"{prefix}.{k}" if prefix else k
        out.update(_flat(v, key) if isinstance(v, dict) else {key: v})
    return out


async def main(trace_ids: list[str]) -> None:
    if config.decision_provider == "jev":
        url, key, model = config.jev_url, config.jev_api_key, config.jev_model
    else:
        url, key, model = config.decision_url, config.decision_api_key, config.decision_model
    client = build_client(config.decision_provider, url, key, model, deadline_ms=5000)  # offline: no deadline
    ids = [q.id for q in policy.HOT_PATH]
    for trace_id in trace_ids:
        print(f"\n=== trace {trace_id}")
        agent_last = GREETING
        for attrs in map(_flat, _turns(trace_id)):
            raw = attrs.get("prompt.raw")
            caller = attrs.get("turn.merged_text") or (json.loads(raw).get("voicePrompt") if raw else None)
            if caller:
                started = time.perf_counter()
                answers = await client.ask(policy.build_state(agent_last, caller), policy.HOT_PATH) or {}
                ms = (time.perf_counter() - started) * 1000
                print(f"\nagent:  {agent_last}\ncaller: {caller}\n  request {ms:.0f} ms")
                for qid in ids:
                    old = attrs.get(f"decision.{qid}")
                    old_p = attrs.get(f"decision.{qid}_p")
                    new = answers.get(qid)
                    was = f"{old} ({old_p:.2f})" if old is not None and old_p is not None else "-"
                    now = f"{new.value} ({new.p:.2f})" if new else "-"
                    print(f"  {qid:<10} was {was:<28} now {now}")
            agent_last = attrs.get("turn.history_heard_only") or attrs.get("turn.sent_text") or agent_last


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    asyncio.run(main(sys.argv[1:]))
