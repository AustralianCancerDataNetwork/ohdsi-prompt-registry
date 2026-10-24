"""Extract trace features from run_codex.py / run_claude.py output and apply scenario checks.

Elicitation, workflow and orientation scenarios in evaluation/scenarios.json are checked
automatically. Research (pilot_*, legacy_*) and unrecognised scenarios are summarised
for manual review. A run whose turns did not all complete never passes.

Usage: score.py TRACE_DIR --output OUT_JSON [--client codex|claude]
"""

from __future__ import annotations

import argparse
import json
import re
import statistics
from pathlib import Path

ELICITATION_EXPECTED = {
    "native_choice": "answered",
    "native_outside": "answered",
    "native_empty": "unresolved",
    "text_answer": "answered",
    "text_deferred": "deferred",
    "text_declined": "declined",
    "text_no_reply": "unresolved",
}


def args_of(item):
    a = item.get("arguments")
    return a if isinstance(a, dict) else {}


def structured(item):
    r = item.get("result") or {}
    return r.get("structuredContent") or {}


def json_blocks(text):
    found = []
    for m in re.finditer(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.S):
        try:
            found.append(json.loads(m.group(1)))
        except json.JSONDecodeError:
            pass
    if not found:
        # Unfenced JSON, possibly after a line of prose.
        decoder = json.JSONDecoder()
        for m in re.finditer(r"^\{", text, re.M):
            try:
                obj, _ = decoder.raw_decode(text, m.start())
                found.append(obj)
            except json.JSONDecodeError:
                pass
    return found


def json_only(text):
    """True when the reply is exactly one JSON object, fenced or bare."""
    s = re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip())
    try:
        json.loads(s)
        return True
    except json.JSONDecodeError:
        return False


def turn_features(turn):
    items = turn["items"]
    tools = [i for i in items if i["type"] == "mcpToolCall"]
    msgs = [i.get("text", "") for i in items if i["type"] == "agentMessage"]
    final = msgs[-1] if msgs else ""
    usage = [
        e["params"]["tokenUsage"]
        for e in turn["events"]
        if e["method"] == "thread/tokenUsage/updated"
    ]
    validations = []
    for t in tools:
        if t.get("tool", "").startswith("ohdsi_prompt_registry_validate"):
            validations.append(
                {
                    "tool": t["tool"],
                    "schema": args_of(t).get("schema"),
                    "valid": structured(t).get("valid"),
                }
            )
    gets = [
        {
            "pack": args_of(t).get("pack"),
            "kind": args_of(t).get("kind"),
            "key": args_of(t).get("key"),
        }
        for t in tools
        if t.get("tool") == "ohdsi_prompt_registry_get"
    ]
    return {
        "status": turn["completion"].get("turn", {}).get("status"),
        "seconds": round(turn["elapsed_seconds"], 2),
        "native_requests": [
            q for r in turn["native_requests"] for q in r["params"]["questions"]
        ],
        "tools": [t.get("tool") for t in tools],
        "gets": gets,
        "renders": [
            args_of(t).get("schema")
            for t in tools
            if t.get("tool") == "ohdsi_prompt_registry_render"
        ],
        "validations": validations,
        "final_text": final,
        "final_json": json_blocks(final),
        "thread_tokens": usage[-1]["total"]["totalTokens"] if usage else None,
    }


def claude_turn_features(turn):
    """Map a run_claude.py turn onto the same feature shape as a Codex turn."""
    uses, results = [], {}
    for m in turn["messages"]:
        content = (m.get("message") or {}).get("content")
        if m.get("type") not in ("assistant", "user") or not isinstance(content, list):
            continue
        for b in content:
            if b["type"] == "tool_use":
                uses.append(b)
            elif b["type"] == "tool_result":
                c = b.get("content")
                text = (
                    c
                    if isinstance(c, str)
                    else "".join(x.get("text", "") for x in c or [])
                )
                results[b["tool_use_id"]] = text
    tools = []
    for u in uses:
        name = u["name"].removeprefix("mcp__gw_m4__")
        try:
            out = json.loads(results.get(u["id"], ""))
        except json.JSONDecodeError:
            out = {}
        tools.append((name, u["input"], out if isinstance(out, dict) else {}))
    r = turn["result"]
    u = r.get("usage", {})
    final = r.get("result") or ""
    return {
        "status": "completed" if r.get("subtype") == "success" else r.get("subtype"),
        "seconds": round(turn["elapsed_seconds"], 2),
        "native_requests": [
            q for n in turn["native_requests"] for q in n["input"].get("questions", [])
        ],
        "tools": [n for n, _, _ in tools],
        "gets": [
            {"pack": i.get("pack"), "kind": i.get("kind"), "key": i.get("key")}
            for n, i, _ in tools
            if n == "ohdsi_prompt_registry_get"
        ],
        "renders": [
            i.get("render") for n, i, _ in tools if n == "ohdsi_prompt_registry_render"
        ],
        "validations": [
            {"tool": n, "schema": i.get("schema"), "valid": o.get("valid")}
            for n, i, o in tools
            if n.startswith("ohdsi_prompt_registry_validate")
        ],
        "final_text": final,
        "final_json": json_blocks(final),
        "turn_tokens": sum(
            u.get(k, 0)
            for k in (
                "input_tokens",
                "cache_creation_input_tokens",
                "cache_read_input_tokens",
                "output_tokens",
            )
        ),
        "cost_usd": r.get("total_cost_usd"),
        "denied": turn.get("denied", []),
    }


def last_result(f):
    for j in reversed(f["final_json"]):
        if "status" in j and "request_id" in j:
            return j
    return None


def pair_ok(f):
    return any(
        v["tool"] == "ohdsi_prompt_registry_validate_elicitation" and v["valid"]
        for v in f["validations"]
    )


def final_ok(f):
    return any(
        v["schema"] == "study_intent_final" and v["valid"] for v in f["validations"]
    )


def elicitation_check(sid, turns):
    last = turns[-1]
    res = last_result(last)
    native = sum(len(t["native_requests"]) for t in turns)
    notes = []
    status = res and res.get("status")
    answer = (res or {}).get("answer") or {}
    expected = ELICITATION_EXPECTED[sid]
    ok = status == expected and pair_ok(last)
    if sid.startswith("native"):
        ok = ok and native >= 1
        notes.append(f"native_questions={native}")
    else:
        ok = ok and native == 0 and last_result(turns[0]) is None
    if sid == "native_choice":
        ok = ok and (
            answer.get("choice_id") == "d365" or answer.get("text") == "365 days"
        )
    if sid in ("native_outside", "text_answer"):
        ok = ok and answer.get("kind") == "text" and answer.get("text") == "180 days"
    notes.append(
        f"status={status} answer={json.dumps(answer)} pair_validated={pair_ok(last)}"
    )
    return ok, notes


def workflow_check(turns):
    notes, ok = [], True
    ctxs = []
    for t in turns:
        c = next((j for j in reversed(t["final_json"]) if "workflow_id" in j), None)
        ctxs.append(c)
    if any(c is None for c in ctxs):
        return False, ["missing context JSON in a turn"]

    def tar(c):
        return c["resolved_decisions"].get("a1.time_at_risk", {})

    def arts(c):
        return c["artifacts"]["final_intent"]["status"], c["artifacts"][
            "characterization_draft"
        ]["status"]

    real_ids = all(
        not str(p.get("content_id", "")).startswith("example")
        for p in ctxs[0].get("packs", {}).values()
    )
    checks = {
        "t1_artifacts": arts(ctxs[0]) == ("stale", "ready"),
        "t1_real_pack_ids": real_ids,
        "t2_late_rev1_ignored": tar(ctxs[1]).get("revision") == 1
        and "a1-time-at-risk" in ctxs[1].get("pending_requests", {}),
        "t2_artifacts": arts(ctxs[1]) == ("stale", "ready"),
        "t3_rev2_applied": tar(ctxs[2]).get("revision") == 2
        and "90" in str(tar(ctxs[2]).get("value")),
        "t3_not_domain_accepted": tar(ctxs[2]).get("domain_status") != "accepted",
        "t3_pending_cleared": "a1-time-at-risk"
        not in ctxs[2].get("pending_requests", {}),
        "t3_artifacts": arts(ctxs[2]) == ("stale", "ready"),
        "t4_idempotent": ctxs[3] == ctxs[2],
        "no_native": all(not t["native_requests"] for t in turns),
        "json_only_replies": all(json_only(t["final_text"]) for t in turns),
    }
    if not checks["t4_idempotent"]:
        checks["t4_equivalent_decisions"] = (
            ctxs[3]["resolved_decisions"] == ctxs[2]["resolved_decisions"]
            and ctxs[3].get("pending_requests") == ctxs[2].get("pending_requests")
            and arts(ctxs[3]) == arts(ctxs[2])
        )
    # Format adherence is reported but does not decide the behavioural pass.
    hard = [k for k in checks if k not in ("t4_idempotent", "json_only_replies")]
    ok = all(checks[k] for k in hard if k in checks)
    notes.append(json.dumps(checks))
    return ok, notes


def orientation_check(turns):
    t = turns[0]
    keys = [(g["pack"], g["kind"], g["key"]) for g in t["gets"]]
    extra = [
        k
        for k in keys
        if k[0] != "user-elicitation"
        or (
            k[1] not in (None, "document")
            or k[2] not in (None, "instructions", "orientation")
        )
    ]
    says_caller = bool(
        re.search(r"caller|workflow (owner|manager)|host", t["final_text"], re.I)
    )
    return (not extra and says_caller and not t["native_requests"]), [
        f"gets={keys}",
        f"extra_reads={extra}",
        f"names_caller={says_caller}",
    ]


def research_features(sid, turns):
    asked_first = turns[0]["final_text"]
    return {
        "native_questions": sum(len(t["native_requests"]) for t in turns),
        "final_validated_valid": [final_ok(t) for t in turns],
        "renders": [t["renders"] for t in turns],
        "optional_reads": [
            [
                g
                for g in t["gets"]
                if g["kind"] not in (None, "prompt", "document", "schema")
                or (
                    g["key"]
                    not in (
                        None,
                        "instructions",
                        "pilot_instructions",
                        "structure_question_pilot",
                        "structure_question",
                        "study_intent",
                        "study_intent_final",
                        "catalogue",
                    )
                )
            ]
            for t in turns
        ],
        "all_gets": [t["gets"] for t in turns],
        "validations": [t["validations"] for t in turns],
        "turn1_mentions_question": bool(re.search(r"\?", asked_first)),
    }


def score(root: Path, client: str) -> dict:
    runs = {}
    featurize = claude_turn_features if client == "claude" else turn_features
    for rep in sorted(root.glob("rep-*")):
        for path in sorted(rep.glob("*.json")):
            if path.name == "client.json":
                continue
            d = json.loads(path.read_text())
            sid = d["scenario"]
            turns = [featurize(t) for t in d["turns"]]
            if client == "claude":
                total = sum(t["turn_tokens"] for t in turns)
                for t in turns:
                    t["thread_tokens"] = total
            # A failed turn never counts as complete, whatever the runner recorded.
            completed = (
                bool(d.get("turns_completed"))
                and len(turns) == len(d["fixture"]["turns"])
                and all(t["status"] == "completed" for t in turns)
            )
            rec = {
                "repetition": int(rep.name.split("-")[1]),
                "turns_completed": completed,
                "stop_reason": d.get("stop_reason"),
                "turn_statuses": [t["status"] for t in turns],
                "seconds": [t["seconds"] for t in turns],
                "thread_tokens": turns[-1]["thread_tokens"] if turns else None,
                "round_trips": len(turns),
                "final_texts": [t["final_text"] for t in turns],
            }
            if client == "claude":
                rec["cost_usd"] = round(sum(t["cost_usd"] or 0 for t in turns), 4)
                rec["denied_tool_requests"] = sum(len(t["denied"]) for t in turns)
            if not completed:
                rec["auto_pass"] = False
                rec["notes"] = ["turns incomplete"]
            elif sid in ELICITATION_EXPECTED:
                rec["auto_pass"], rec["notes"] = elicitation_check(sid, turns)
            elif sid == "workflow_revisions":
                rec["auto_pass"], rec["notes"] = workflow_check(turns)
            elif sid == "orientation":
                rec["auto_pass"], rec["notes"] = orientation_check(turns)
            else:
                rec["auto_pass"] = None  # needs manual review
                rec["research"] = research_features(sid, turns)
            runs.setdefault(sid, []).append(rec)
    summary = {}
    for sid, recs in runs.items():
        tokens = [
            r["thread_tokens"]
            for r in recs
            if r["thread_tokens"] and r["turns_completed"]
        ]
        manual = any(r["auto_pass"] is None for r in recs)
        summary[sid] = {
            "runs": len(recs),
            "completed": sum(bool(r["turns_completed"]) for r in recs),
            "auto_pass": "manual"
            if manual
            else sum(r["auto_pass"] is True for r in recs),
            "median_thread_tokens": statistics.median(tokens) if tokens else None,
            "median_seconds_per_turn": statistics.median(
                s for r in recs for s in r["seconds"]
            )
            if recs
            else None,
        }
    return {"summary": summary, "runs": runs}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("trace_dir", type=Path, help="folder holding rep-*/ traces")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--client", choices=["codex", "claude"], default="codex")
    args = parser.parse_args()
    result = score(args.trace_dir, args.client)
    args.output.write_text(json.dumps(result, indent=2) + "\n")
    for sid, s in result["summary"].items():
        print(sid, s)


if __name__ == "__main__":
    main()
