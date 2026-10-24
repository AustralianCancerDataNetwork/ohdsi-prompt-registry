"""Claude runner configuration and trace scoring; these do not call a model."""

from __future__ import annotations

import json
import sys
from pathlib import Path

EVALUATION = Path(__file__).parents[1] / "evaluation"
sys.path.insert(0, str(EVALUATION))

import run_claude  # noqa: E402
import score  # noqa: E402


def test_registry_host_uses_only_supplied_paths(tmp_path):
    root = tmp_path / "registry"
    config = run_claude.mcp_config(tmp_path / "installed", root)
    server = config["mcpServers"]["gw_m4"]
    assert server["command"] == str(root / ".venv/bin/python")
    assert server["args"] == [str(root / "evaluation/serve_registry.py")]
    # Only the candidate is put on the path; groundworkers comes from the locked .venv.
    assert server["env"]["PYTHONPATH"] == str(tmp_path / "installed")


def test_claude_command_isolates_settings_and_offers_only_the_question_tool(tmp_path):
    config = tmp_path / "mcp.json"
    native = run_claude.command("/opt/claude", config, True, "stdio", "m", "low")
    text = run_claude.command("/opt/claude", config, False, "stdio", "m", "low")

    assert native[0] == "/opt/claude"
    for cmd in (native, text):
        assert "--strict-mcp-config" in cmd
        assert cmd[cmd.index("--mcp-config") + 1] == str(config)
        assert cmd[cmd.index("--setting-sources") + 1] == ""
        assert "--no-session-persistence" in cmd
    assert native[native.index("--tools") + 1] == "AskUserQuestion"
    assert text[text.index("--tools") + 1] == ""
    assert native[native.index("--model") + 1] == "m"
    assert native[native.index("--effort") + 1] == "low"
    assert "--permission-prompt-tool" in native
    assert "--permission-prompts" in run_claude.command(
        "c", config, True, "host", "m", "low"
    )


def claude_turn(final_text: str, tools: list[tuple[str, dict, dict]]) -> dict:
    uses = [
        {
            "type": "tool_use",
            "id": f"t{i}",
            "name": f"mcp__gw_m4__{name}",
            "input": args,
        }
        for i, (name, args, _) in enumerate(tools)
    ]
    results = [
        {"type": "tool_result", "tool_use_id": f"t{i}", "content": json.dumps(out)}
        for i, (_, _, out) in enumerate(tools)
    ]
    return {
        "elapsed_seconds": 1.0,
        "native_requests": [],
        "denied": [],
        "messages": [
            {"type": "assistant", "message": {"content": uses}},
            {"type": "user", "message": {"content": results}},
        ],
        "result": {
            "subtype": "success",
            "result": final_text,
            "usage": {"input_tokens": 100, "output_tokens": 20},
            "total_cost_usd": 0.01,
        },
    }


def write_trace(root: Path, scenario: str, turns: list[dict], completed=True) -> None:
    dest = root / "rep-1" / f"{scenario}.json"
    dest.parent.mkdir(parents=True, exist_ok=True)
    record = {
        "scenario": scenario,
        "fixture": {"id": scenario, "turns": [{} for _ in turns]},
        "turns": turns,
        "turns_completed": completed,
    }
    dest.write_text(json.dumps(record))


def test_scorer_checks_elicitation_and_leaves_unknown_scenarios_for_review(tmp_path):
    deferred = json.dumps({"request_id": "m4-period", "status": "deferred"})
    pair = ("ohdsi_prompt_registry_validate_elicitation", {}, {"valid": True})
    # Text scenarios ask in turn 1 and return the result after the reply in turn 2.
    ask = claude_turn("Which follow-up period?", [])
    write_trace(tmp_path, "text_deferred", [ask, claude_turn(deferred, [pair])])
    write_trace(tmp_path, "site_review_new", [claude_turn("done", [])])
    write_trace(tmp_path, "text_declined", [ask, claude_turn(deferred, [pair])])

    summary = score.score(tmp_path, "claude")["summary"]

    assert summary["text_deferred"]["auto_pass"] == 1
    assert summary["text_declined"]["auto_pass"] == 0  # wrong outcome for scenario
    assert summary["site_review_new"]["auto_pass"] == "manual"
    assert summary["text_deferred"]["median_thread_tokens"] == 240


def test_scorer_never_passes_an_incomplete_run(tmp_path):
    deferred = json.dumps({"request_id": "m4-period", "status": "deferred"})
    pair = ("ohdsi_prompt_registry_validate_elicitation", {}, {"valid": True})
    ask = claude_turn("Which follow-up period?", [])
    write_trace(tmp_path, "text_deferred", [ask, claude_turn(deferred, [pair])], False)

    summary = score.score(tmp_path, "claude")["summary"]

    assert summary["text_deferred"]["completed"] == 0
    assert summary["text_deferred"]["auto_pass"] == 0
