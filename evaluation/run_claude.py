"""Explicit opt-in Claude Code evaluation: same fixtures and boundary as run_codex.py.

Each scenario/repetition is a fresh headless `claude -p` stream-json process. The only
tools offered are AskUserQuestion (native-mode scenarios) and the isolated gw_m4
registry MCP server. User and project settings, hooks, CLAUDE.md, auto-memory and
session persistence are disabled. Scripted native answers are synthetic; they do not
establish human provenance.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import shutil
import subprocess
import sys
import time
from pathlib import Path

from run_codex import BOUNDARY, host_versions

TURN_TIMEOUT = 300


def mcp_config(installed: Path, root: Path) -> dict:
    """Bundled-only registry host; the user's MCP configuration is not read."""
    return {
        "mcpServers": {
            "gw_m4": {
                "command": str(root / ".venv/bin/python"),
                "args": [str(root / "evaluation/serve_registry.py")],
                "env": {"PYTHONPATH": str(installed)},
            }
        }
    }


def command(
    claude: str, config: Path, native: bool, prompt_tool: str, model: str, effort: str
) -> list[str]:
    cmd = [
        claude, "-p", "--verbose",
        "--input-format", "stream-json", "--output-format", "stream-json",
        "--strict-mcp-config", "--mcp-config", str(config),
        "--setting-sources", "", "--settings", json.dumps({"autoMemoryEnabled": False}),
        "--tools", "AskUserQuestion" if native else "",
        "--allowedTools", "mcp__gw_m4__*",
        "--no-session-persistence",
        "--model", model, "--effort", effort,
    ]  # fmt: skip
    if prompt_tool == "stdio":
        cmd += ["--permission-prompt-tool", "stdio"]
    else:
        cmd += ["--permission-prompts", "host"]
    return cmd


class Session:
    def __init__(self, cmd: list[str], cwd: Path):
        self.cmd, self.cwd = cmd, cwd
        self.messages: list[dict] = []
        self.native_requests: list[dict] = []
        self.denied: list[dict] = []
        self.native_answer: str | None = None
        self.result: asyncio.Future | None = None
        self.stderr = ""

    async def start(self):
        self.proc = await asyncio.create_subprocess_exec(
            *self.cmd,
            cwd=self.cwd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=2**24,
        )
        self.reader = asyncio.create_task(self._read())
        await self.send(
            {
                "type": "control_request",
                "request_id": "init",
                "request": {"subtype": "initialize"},
            }
        )

    async def send(self, m: dict):
        self.proc.stdin.write((json.dumps(m) + "\n").encode())
        await self.proc.stdin.drain()

    async def _control(self, m: dict):
        req = m["request"]
        if (
            req.get("subtype") == "can_use_tool"
            and req.get("tool_name") == "AskUserQuestion"
        ):
            self.native_requests.append(req)
            inp = dict(req["input"])
            answers = {}
            if self.native_answer is not None:
                answers = {
                    q["question"]: self.native_answer for q in inp.get("questions", [])
                }
            inp["answers"] = answers
            response = {"behavior": "allow", "updatedInput": inp}
        else:
            # Anything other than the native question tool is refused, never approved.
            self.denied.append(req)
            response = {
                "behavior": "deny",
                "message": "Not permitted in this evaluation.",
            }
        await self.send(
            {
                "type": "control_response",
                "response": {
                    "subtype": "success",
                    "request_id": m["request_id"],
                    "response": response,
                },
            }
        )

    async def _read(self):
        while line := await self.proc.stdout.readline():
            try:
                m = json.loads(line)
            except json.JSONDecodeError:
                continue
            if m.get("type") == "stream_event":
                continue
            m["_t"] = time.time()
            self.messages.append(m)
            if m.get("type") == "control_request":
                await self._control(m)
            if m.get("type") == "result" and self.result and not self.result.done():
                self.result.set_result(m)
        if self.result and not self.result.done():
            self.result.set_exception(RuntimeError("claude closed its output"))

    async def turn(self, text: str, native_answer: str | None) -> dict:
        self.native_answer = native_answer
        start = len(self.messages)
        self.native_requests, self.denied = [], []
        self.result = asyncio.get_running_loop().create_future()
        t0 = time.monotonic()
        await self.send(
            {
                "type": "user",
                "message": {"role": "user", "content": text},
                "parent_tool_use_id": None,
                "session_id": "",
            }
        )
        result = await asyncio.wait_for(self.result, TURN_TIMEOUT)
        return {
            "elapsed_seconds": time.monotonic() - t0,
            "result": result,
            "messages": self.messages[start:],
            "native_requests": self.native_requests,
            "denied": self.denied,
        }

    async def close(self):
        self.proc.stdin.close()
        try:
            await asyncio.wait_for(self.proc.wait(), 20)
        except TimeoutError:
            self.proc.terminate()
            await self.proc.wait()
        self.stderr = (await self.proc.stderr.read()).decode(errors="replace")
        self.reader.cancel()


async def run_case(args: argparse.Namespace, case: dict, rep: int, out: Path) -> dict:
    native = case["mode"] == "plan"
    cmd = command(
        args.claude, args.mcp_config, native, args.prompt_tool, args.model, args.effort
    )
    record = {
        "scenario": case["id"],
        "repetition": rep,
        "fixture": case,
        "command": cmd,
        "turns": [],
    }
    s = Session(cmd, args.cwd)
    try:
        await s.start()
        for i, turn in enumerate(case["turns"]):
            text = (BOUNDARY if i == 0 else "") + turn["text"]
            r = await s.turn(text, turn.get("native_answer"))
            record["turns"].append(r)
            if r["result"].get("subtype") != "success":
                record["stop_reason"] = r["result"].get("subtype")
                break
        record["turns_completed"] = "stop_reason" not in record and len(
            record["turns"]
        ) == len(case["turns"])
    except (TimeoutError, RuntimeError) as e:
        record["turns_completed"] = False
        record["stop_reason"] = f"{type(e).__name__}: {e}"
    finally:
        await s.close()
        record["init"] = next(
            (m for m in s.messages if m.get("subtype") == "init"), None
        )
        record["stderr"] = s.stderr[-4000:]
    dest = out / f"rep-{rep}" / f"{case['id']}.json"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(json.dumps(record, indent=2) + "\n")
    print(
        f"rep={rep} scenario={case['id']} turns_completed={record['turns_completed']}",
        flush=True,
    )
    return record


async def exercise(args: argparse.Namespace) -> None:
    cases = json.loads(args.fixtures.read_text())
    if args.scenario:
        cases = [c for c in cases if c["id"] in args.scenario]
    if not cases:
        raise ValueError("No selected scenarios")
    if any(c["mode"] == "plan" for c in cases):
        # Preflight: confirm the native question tool reaches this host before the matrix.
        probe = next(c for c in cases if c["mode"] == "plan")
        print("Preflight: checking the native question tool...", flush=True)
        rec = await run_case(args, probe, 0, args.output / "preflight")
        tools = (rec.get("init") or {}).get("tools")
        asked = any(t["native_requests"] for t in rec["turns"])
        print(
            f"Preflight tools={tools} native_question_reached_host={asked}", flush=True
        )
        if not asked:
            sys.exit(
                "STOP: no native question reached the host. Check that this Claude Code "
                "version supports --permission-prompt-tool stdio, or try --prompt-tool host."
            )
    semaphore = asyncio.Semaphore(args.workers)

    async def bounded(case: dict, rep: int) -> dict:
        async with semaphore:
            return await run_case(args, case, rep, args.output)

    await asyncio.gather(
        *(bounded(c, r) for r in range(1, args.repetitions + 1) for c in cases)
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-live", action="store_true", required=True)
    parser.add_argument("--installed", type=Path, required=True)
    parser.add_argument("--fixtures", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--cwd", type=Path, required=True)
    parser.add_argument(
        "--model",
        required=True,
        help="Model ID to evaluate. Required: choose deliberately, a full matrix is 42+ runs",
    )
    parser.add_argument("--effort", choices=["low", "medium", "high"], default="low")
    parser.add_argument(
        "--claude", help="Claude Code binary (default: `claude` on PATH)"
    )
    parser.add_argument("--scenario", action="append")
    parser.add_argument("--repetitions", type=int, choices=range(1, 4), default=3)
    parser.add_argument("--workers", type=int, choices=range(1, 7), default=3)
    parser.add_argument("--prompt-tool", choices=["stdio", "host"], default="stdio")
    args = parser.parse_args()

    args.claude = args.claude or shutil.which("claude")
    if not args.claude:
        sys.exit("STOP: no `claude` on PATH; pass --claude <binary>.")
    if any(args.output.glob("rep-*")) or (args.output / "preflight").exists():
        sys.exit(f"STOP: {args.output} already holds results; choose a new --output.")
    root = Path(__file__).absolute().parent.parent
    args.installed = args.installed.absolute()
    args.cwd = args.cwd.absolute()
    args.cwd.mkdir(parents=True, exist_ok=True)
    args.output.mkdir(parents=True, exist_ok=True)
    args.mcp_config = args.output / "mcp-config.json"
    args.mcp_config.write_text(
        json.dumps(mcp_config(args.installed, root), indent=2) + "\n"
    )
    version = subprocess.run(
        [args.claude, "--version"], capture_output=True, text=True, check=False
    ).stdout.strip()
    (args.output / "client.json").write_text(
        json.dumps(
            {
                "client": "claude-code",
                "version": version,
                "model": args.model,
                "effort": args.effort,
                "host_versions": host_versions(root, args.installed),
            },
            indent=2,
        )
        + "\n"
    )
    asyncio.run(exercise(args))


if __name__ == "__main__":
    main()
