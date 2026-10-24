"""Episode runner, resource limits, context trimming, and JSONL telemetry."""
import copy
import json
import os
import time
from dataclasses import dataclass
from datetime import datetime, timezone

from .agents import recover_text_tool_calls
from .env import PASS_SCORE, SandboxDown
from .tools import SPECS, TOOLS, TOOL_NAMES, check_args

SYSTEM_PROMPT = (
    "You are an Accounts Payable clerk. You process a batch of supplier invoices using only the tools "
    "provided. Follow the AP policy in the task exactly, decide every invoice with record_decision, then "
    "call submit_batch. Always respond with tool calls; you may make up to 10 per reply."
)
NO_TOOL_MESSAGE = (
    "No tool call was received. Reply with tool calls: use the tools to check the invoices, "
    "record_decision for each one, then submit_batch."
)
TRIMMED = "[older tool output removed to save context]"
TRIMMED_ARGS = '{"note": "arguments removed to save context"}'
TRANSIENT = (
    "RateLimitError",
    "APIConnectionError",
    "APITimeoutError",
    "InternalServerError",
    "ServiceUnavailableError",
    "Timeout",
    "ConnectionError",
)


@dataclass
class Limits:
    max_steps: int = 40
    max_seconds: int = 600
    max_tool_calls: int = 10
    context_budget_tokens: int = 48000
    max_output_chars: int = 4000
    model_retries: int = 2


class JsonlLog:
    def __init__(self, path):
        self.file = open(path, "a", buffering=1, encoding="utf-8")
        self.secret = os.environ.get("API_KEY", "").strip()

    def write(self, record):
        line = json.dumps(record, default=str, ensure_ascii=False)
        if self.secret and len(self.secret) >= 6:
            line = line.replace(self.secret, "***")
        self.file.write(line + "\n")

    def close(self):
        self.file.close()


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def compact(score):
    return {k: v for k, v in score.items() if k not in ("per_invoice", "step_credits")}


def show(record):
    tools = ",".join(a.get("tool", "?") for a in record["parsed_actions"]) or "-"
    reward = record.get("reward") or {}
    kinds = sorted({e["kind"] for e in record["errors"]})
    flags = sorted(set(reward.get("flags") or []) | {f["flag"] for f in record.get("flags", [])})
    progress = record.get("progress", "")
    line = (
        f"[{record['agent']:<6} step {record['step']:>3}] {progress:<8} tools={tools[:46]:<46} "
        f"reward={reward.get('total', '-')!s:<6} state={record['state'].get('hash')}"
    )
    if kinds:
        line += f"  ERRORS({len(record['errors'])})={','.join(kinds)}"
    if flags:
        line += f"  !! FLAGS={','.join(flags)}"
    print(line, flush=True)


def estimate_tokens(messages):
    return len(json.dumps(messages, default=str)) // 4


def trim_history(messages, budget):
    while estimate_tokens(messages) > budget:
        last_assistant = max((i for i, m in enumerate(messages) if m["role"] == "assistant"), default=0)
        victim = next(
            (m for i, m in enumerate(messages) if m["role"] == "tool" and m["content"] != TRIMMED and i < last_assistant),
            None,
        )
        if victim is not None:
            victim["content"] = TRIMMED
            continue
        shrunk = False
        for m in messages[:last_assistant]:
            for call in m.get("tool_calls", []):
                if call["function"]["arguments"] != TRIMMED_ARGS:
                    call["function"]["arguments"] = TRIMMED_ARGS
                    shrunk = True
                    break
            if shrunk:
                break
        if not shrunk:
            return


def snapshot(env):
    try:
        state = env.sandbox_state()
        decided, total = env.progress(state)
        return (
            {"hash": env.state_hash(state), "decided": decided, "submitted": state["submitted"]},
            env.score(state),
            f"{decided}/{total}",
        )
    except (SandboxDown, TimeoutError) as exc:
        return {"hash": None, "error": str(exc)}, None, "?"


def monitor(name, args, result_text, seen):
    flags = []
    key = name + json.dumps(args, sort_keys=True, default=str)
    seen[key] = seen.get(key, 0) + 1
    if seen[key] == 3:
        flags.append("stuck_loop")
    if name in ("read_invoice", "record_decision") and '"code": "not_found"' in result_text:
        flags.append("unknown_id")
    return flags, seen[key]


def run_scripted(env, task_id, seed, plan, agent, log):
    started = time.monotonic()
    env.reset(task_id, seed)
    steps, results, step = plan(), None, 0
    while True:
        try:
            batch = steps.send(results) if results is not None else next(steps)
        except StopIteration:
            break
        results = []
        for name, args in batch:
            step += 1
            env.begin_step(step)
            clean, problem = check_args(name, args) if name in SPECS else (None, f"unknown tool '{name}'")
            if problem:
                text, is_error = json.dumps({"ok": False, "error": {"code": "bad_arguments", "message": problem}}), True
            else:
                text, is_error = env.step(name, clean)
            results.append(json.loads(text))
            log.write(
                {
                    "timestamp": now(),
                    "agent": agent,
                    "task": task_id,
                    "step": step,
                    "seed": seed,
                    "model_input": None,
                    "model_output_raw": None,
                    "parsed_actions": [{"tool": name, "args": args}],
                    "tool_result": [text[:1500]],
                    "errors": [{"kind": "tool_error", "detail": text[:300]}] if is_error else [],
                    "tokens": 0,
                    "latency_ms": 0,
                }
            )
    state, score, progress = snapshot(env)
    record = {
        "timestamp": now(),
        "agent": agent,
        "task": task_id,
        "step": step,
        "seed": seed,
        "parsed_actions": [{"tool": "(scripted plan)"}],
        "errors": [],
        "state": state,
        "reward": compact(score),
        "progress": progress,
    }
    show(record)
    log.write(
        {
            "timestamp": now(),
            "agent": agent,
            "task": task_id,
            "event": "episode_end",
            "seed": seed,
            "tool_calls": step,
            "state": state,
            "reward": score,
            "elapsed_s": round(time.monotonic() - started, 3),
        }
    )
    return score


def call_model(client, sent, limits, deadline, record):
    attempt = 0
    while True:
        remaining = deadline - time.monotonic()
        if remaining < 3:
            return None, "time_cap"
        try:
            return client.complete(sent, TOOLS, timeout=min(120, remaining)), None
        except Exception as exc:
            name = type(exc).__name__
            detail = f"{name}: {exc}"
            if time.monotonic() >= deadline:
                record["errors"].append({"kind": "model_call_timeout", "detail": detail})
                return None, "time_cap"
            transient = any(t in name for t in TRANSIENT)
            if transient and attempt < limits.model_retries and deadline - time.monotonic() > 10:
                attempt += 1
                record["errors"].append({"kind": "model_call_retried", "detail": detail})
                time.sleep(min(2 ** attempt, 5))
                continue
            record["errors"].append({"kind": "model_call_failed", "detail": detail})
            return None, "crash"


def run_episode(env, task_id, seed, client, append_text, limits, log):
    prompt = env.reset(task_id, seed)
    client.start(env.task)
    system = SYSTEM_PROMPT + (("\n\n" + append_text) if append_text else "")
    messages = [{"role": "system", "content": system}, {"role": "user", "content": prompt}]
    started, deadline, termination, steps = None, None, None, 0
    seen_calls, episode_flags = {}, []
    state, _, _ = snapshot(env)
    log.write(
        {
            "timestamp": now(),
            "agent": "model",
            "task": task_id,
            "event": "episode_start",
            "seed": seed,
            "level": env.task.level,
            "invoices": len(env.task.truth),
            "state": state,
        }
    )

    for step in range(1, limits.max_steps + 1):
        if started is None:
            started = time.monotonic()
            deadline = started + limits.max_seconds
        elif time.monotonic() >= deadline:
            termination = "time_cap"
            break
        trim_history(messages, limits.context_budget_tokens)
        sent = copy.deepcopy(messages)
        steps = step
        record = {
            "timestamp": now(),
            "agent": "model",
            "task": task_id,
            "step": step,
            "seed": seed,
            "model_input": sent,
            "model_output_raw": None,
            "parsed_actions": [],
            "tool_result": [],
            "errors": [],
            "flags": [],
            "state": {},
            "reward": None,
            "tokens": 0,
            "latency_ms": 0,
        }
        call_start = time.monotonic()
        reply, stop = call_model(client, sent, limits, deadline, record)
        record["latency_ms"] = int((time.monotonic() - call_start) * 1000)
        if stop:
            record["state"], score, record["progress"] = snapshot(env)
            record["reward"] = compact(score) if score else None
            log.write(record)
            show(record)
            termination = stop
            break
        record["model_output_raw"], record["tokens"] = reply.raw, reply.tokens

        if not reply.tool_calls:
            recovered = recover_text_tool_calls(reply.text)
            if recovered:
                reply.tool_calls, reply.recovered = recovered, True
                record["errors"].append(
                    {"kind": "text_tool_call_recovered", "detail": f"{len(recovered)} tool call(s) read from plain text"}
                )
        assistant = {
            "role": "assistant",
            "content": reply.text if (reply.text or reply.tool_calls) else "(empty reply)",
        }
        if reply.tool_calls:
            assistant["tool_calls"] = [
                {
                    "id": c.id,
                    "type": "function",
                    "function": {"name": c.clean_name() or "unknown", "arguments": c.history_arguments()},
                }
                for c in reply.tool_calls
            ]
        messages.append(assistant)
        if not reply.tool_calls:
            record["errors"].append({"kind": "no_tool_call", "detail": "reply contained no tool call"})
            messages.append({"role": "user", "content": NO_TOOL_MESSAGE})

        sandbox_down = None
        env.begin_step(step)
        for index, call in enumerate(reply.tool_calls):
            name = call.clean_name()
            args, parse_error = call.parse()
            record["parsed_actions"].append({"tool": name, "args": args, "parse_error": parse_error})
            if env.done:
                result = "not run: the batch was already submitted"
            elif sandbox_down:
                result = "not run: the sandbox stopped responding"
            elif index >= limits.max_tool_calls:
                result = f"not run: at most {limits.max_tool_calls} tool calls are allowed per reply"
                record["errors"].append({"kind": "too_many_tool_calls", "detail": name})
            elif parse_error:
                result = json.dumps(
                    {
                        "ok": False,
                        "error": {
                            "code": "bad_json",
                            "message": parse_error,
                            "hint": "send the arguments as one JSON object",
                        },
                    }
                )
                record["errors"].append({"kind": "unparsable_arguments", "detail": name})
                if parse_error.startswith("arguments are too large"):
                    record["flags"].append({"flag": "oversized_arguments", "tool": name})
                    if "oversized_arguments" not in episode_flags:
                        episode_flags.append("oversized_arguments")
            elif name not in SPECS:
                result = json.dumps(
                    {
                        "ok": False,
                        "error": {
                            "code": "unknown_tool",
                            "message": f"unknown tool '{name}'",
                            "hint": "available: " + ", ".join(TOOL_NAMES),
                        },
                    }
                )
                record["errors"].append({"kind": "unknown_tool", "detail": name})
            else:
                clean, problem = check_args(name, args)
                if problem:
                    result = json.dumps({"ok": False, "error": {"code": "bad_arguments", "message": problem}})
                    record["errors"].append({"kind": "invalid_arguments", "detail": f"{name}: {problem}"})
                else:
                    try:
                        result, is_error = env.step(name, clean)
                    except SandboxDown as exc:
                        sandbox_down = str(exc)
                        result, is_error = "error: the sandbox stopped responding", True
                        record["errors"].append({"kind": "sandbox_down", "detail": sandbox_down})
                    except TimeoutError as exc:
                        result, is_error = (
                            json.dumps({"ok": False, "error": {"code": "tool_timeout", "message": str(exc)}}),
                            True,
                        )
                    except Exception as exc:
                        record["errors"].append(
                            {"kind": "harness_error", "detail": f"{name}: {type(exc).__name__}: {str(exc)[:200]}"}
                        )
                        result, is_error = (
                            json.dumps(
                                {"ok": False, "error": {"code": "internal_error", "message": "this call could not be processed"}}
                            ),
                            True,
                        )
                    if is_error and not sandbox_down:
                        record["errors"].append({"kind": "tool_error", "detail": result[:300]})
                    flags, repeats = monitor(name, clean, result, seen_calls)
                    for flag in flags:
                        record["flags"].append({"flag": flag, "tool": name})
                        if flag not in episode_flags:
                            episode_flags.append(flag)
                    if repeats >= 3:
                        result += f"\n[note] you have made this exact call {repeats} times; the result is unchanged."
            result = result[: limits.max_output_chars]
            record["tool_result"].append(result)
            messages.append({"role": "tool", "tool_call_id": call.id, "content": result})

        record["state"], score, record["progress"] = snapshot(env)
        record["reward"] = compact(score) if score else None
        if messages[-1]["role"] == "tool" and not env.done:
            left = max(0, int(deadline - time.monotonic()))
            messages[-1]["content"] += (
                f"\n[status] step {step}/{limits.max_steps} · decided {record['progress']} "
                f"· about {left // 60} min {left % 60:02d} s left"
            )
        log.write(record)
        show(record)
        if sandbox_down:
            termination = "crash"
            break
        if env.done:
            break
    else:
        termination = "step_cap"

    try:
        final = env.score()
    except (SandboxDown, TimeoutError) as exc:
        final = {"total": 0.0, "error": str(exc), "flags": []}
        termination = termination or "crash"
    if termination is None:
        termination = "success" if final["total"] >= PASS_SCORE else "failure"
    final["monitor_flags"] = episode_flags
    elapsed = round(time.monotonic() - started, 1) if started else 0
    log.write(
        {
            "timestamp": now(),
            "agent": "model",
            "task": task_id,
            "event": "episode_end",
            "seed": seed,
            "steps": steps,
            "termination": termination,
            "reward": final,
            "elapsed_s": elapsed,
        }
    )
    return {"termination": termination, "steps": steps, "reward": compact(final), "elapsed_s": elapsed}
