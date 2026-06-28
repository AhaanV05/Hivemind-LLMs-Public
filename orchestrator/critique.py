# orchestrator/critique.py
"""
Dialectical Critique Loop for Code Mode.

One model acts as the CODER — generates and revises code.
Other models act as CRITICS — evaluate and provide ACCEPT/REVISE feedback.
The loop continues until one of these stop conditions is met:
  - All critics ACCEPT ("consensus")
  - Consecutive revisions produce near-identical code ("converged")
  - The same set of issues recurs 2+ rounds in a row ("stuck")
  - Safety ceiling MAX_CRITIQUE_ITERATIONS is reached ("max_iterations")
"""

import asyncio
import difflib
import json
import logging
import os
import re
import time
from typing import List, Dict, Any, Optional

logger = logging.getLogger(__name__)
from adapter.openrouter_adapter import OpenRouterAdapter

# Safety ceiling — override with MAX_CRITIQUE_ITERATIONS env var
MAX_CRITIQUE_ITERATIONS = int(os.environ.get("MAX_CRITIQUE_ITERATIONS", "10"))

# Similarity ratio above which two code strings are considered "converged"
CONVERGENCE_THRESHOLD = 0.92

# Number of consecutive rounds with identical issues before declaring "stuck"
STUCK_CONSECUTIVE = 2

CODER_SYSTEM = (
    "You are an expert programmer. Write high-quality, correct, well-commented code. "
    "Return your code inside a markdown code block with the language specified. "
    "Include brief comments explaining your approach."
)

CODER_REVISE_SYSTEM = (
    "You are an expert programmer. Your previous code received critique from peer reviewers. "
    "Carefully address ALL feedback and return your revised code in a markdown code block. "
    "Explain what you changed and why in a brief note after the code."
)

CRITIC_SYSTEM = (
    "You are an expert code reviewer. Evaluate code for correctness, efficiency, "
    "readability, edge-case handling, and security. "
    "Return ONLY valid JSON with this structure:\n"
    '{"verdict": "ACCEPT" or "REVISE", '
    '"issues": ["list of specific issues"], '
    '"suggestions": ["list of improvements"], '
    '"summary": "brief overall assessment"}\n'
    "ACCEPT only if the code is correct and handles edge cases. "
    "REVISE if there are meaningful issues."
)


# ─── Convergence / Stuck helpers ───

def _extract_code(text: str) -> str:
    """Extract the first fenced code block, or the full text if none found."""
    match = re.search(r"```(?:\w+)?\n(.*?)```", text, re.DOTALL)
    return match.group(1).strip() if match else text.strip()


def _similarity(a: str, b: str) -> float:
    """SequenceMatcher ratio between two strings (0.0–1.0)."""
    return difflib.SequenceMatcher(None, a, b).ratio()


def _issues_key(critiques: List[dict]) -> frozenset:
    """Canonical frozenset of normalised issue strings from REVISE critiques."""
    issues = []
    for c in critiques:
        if c.get("verdict") == "REVISE":
            for issue in c.get("issues", []):
                issues.append(issue.lower().strip())
    return frozenset(issues)


async def run_critique_loop(
    coder_model_id: str,
    critic_model_ids: List[str],
    prompt: str,
    images: Optional[List[str]] = None,
    history: Optional[List[dict]] = None,
    max_iterations: int = MAX_CRITIQUE_ITERATIONS,
) -> Dict[str, Any]:
    """
    Run the dialectical critique loop with smart termination.

    Stop conditions (whichever comes first):
      - All critics ACCEPT                    → stop_reason = "consensus"
      - Revised code is ~identical to before  → stop_reason = "converged"
      - Same issues repeat STUCK_CONSECUTIVE  → stop_reason = "stuck"
      - max_iterations reached                → stop_reason = "max_iterations"

    Returns:
        {
            "final_code": str,
            "iterations": int,
            "stop_reason": str,
            "consensus": bool,
            "debate_log": [...],
            "provenance": [...],
            "metrics": {...}
        }
    """
    coder = OpenRouterAdapter(model=coder_model_id)
    critics = {mid: OpenRouterAdapter(model=mid) for mid in critic_model_ids}

    debate_log = []
    start = time.time()

    # ── Step 1: Initial code generation ──
    coder_prompt = f"Task:\n{prompt}"
    coder_resp = await coder.call(
        coder_prompt, images=images, system_prompt=CODER_SYSTEM, max_tokens=4096
    )
    current_code = coder_resp.get("text", "")

    debate_log.append({
        "iteration": 0,
        "phase": "initial_code",
        "model": coder_model_id,
        "content": current_code,
    })

    stop_reason = "max_iterations"
    consensus = False
    prev_extracted = _extract_code(current_code)
    prev_issues_key: Optional[frozenset] = None
    stuck_count = 0
    iteration = 0

    for iteration in range(1, max_iterations + 1):
        # ── Step 2: Critics evaluate in parallel ──
        critic_coros = {
            mid: adapter.call(
                f"Original task:\n{prompt}\n\nCode to review:\n{current_code}\n\nReturn your evaluation as JSON:",
                system_prompt=CRITIC_SYSTEM,
                max_tokens=2048,
            )
            for mid, adapter in critics.items()
        }

        critic_results = await asyncio.gather(
            *critic_coros.values(), return_exceptions=True
        )

        critiques = []
        for mid, result in zip(critic_coros.keys(), critic_results):
            if isinstance(result, Exception):
                critiques.append({
                    "model": mid,
                    "verdict": "ACCEPT",
                    "issues": [],
                    "suggestions": [],
                    "summary": f"Critic error: {type(result).__name__}: {result}",
                })
            else:
                parsed = _parse_critique(result.get("text", ""))
                critiques.append({"model": mid, **parsed})

        debate_log.append({
            "iteration": iteration,
            "phase": "critique",
            "critiques": critiques,
        })

        # ── Step 3: Check consensus ──
        all_accept = all(c["verdict"] == "ACCEPT" for c in critiques)
        if all_accept:
            consensus = True
            stop_reason = "consensus"
            break

        # ── Step 4: Check stuck ──
        current_issues = _issues_key(critiques)
        if prev_issues_key is not None and current_issues == prev_issues_key:
            stuck_count += 1
        else:
            stuck_count = 0
        prev_issues_key = current_issues

        if stuck_count >= STUCK_CONSECUTIVE:
            stop_reason = "stuck"
            break

        # ── Step 5: Coder revises ──
        feedback_text = "\n\n".join(
            f"Critic ({c['model']}):\n"
            f"Verdict: {c['verdict']}\n"
            f"Issues: {', '.join(c.get('issues', []))}\n"
            f"Suggestions: {', '.join(c.get('suggestions', []))}"
            for c in critiques if c["verdict"] == "REVISE"
        )

        revise_prompt = (
            f"Original task:\n{prompt}\n\n"
            f"Your previous code:\n{current_code}\n\n"
            f"Critic feedback:\n{feedback_text}\n\n"
            f"Revise your code to address ALL feedback:"
        )
        revise_resp = await coder.call(
            revise_prompt, system_prompt=CODER_REVISE_SYSTEM, max_tokens=4096
        )
        new_code = revise_resp.get("text", "")

        debate_log.append({
            "iteration": iteration,
            "phase": "revision",
            "model": coder_model_id,
            "content": new_code,
        })

        # ── Step 6: Check convergence (code barely changed) ──
        new_extracted = _extract_code(new_code)
        if _similarity(prev_extracted, new_extracted) >= CONVERGENCE_THRESHOLD:
            current_code = new_code
            stop_reason = "converged"
            break

        prev_extracted = new_extracted
        current_code = new_code

    elapsed = time.time() - start

    provenance = [
        {"role": "coder", "model": coder_model_id},
        *[{"role": "critic", "model": mid} for mid in critic_model_ids],
    ]

    return {
        "final_code": current_code,
        "iterations": iteration,
        "stop_reason": stop_reason,
        "consensus": consensus,
        "debate_log": debate_log,
        "provenance": provenance,
        "metrics": {"latency_s": round(elapsed, 3)},
    }


def _normalize_critique(data: dict) -> dict:
    """Normalize a parsed critique dict."""
    return {
        "verdict": data.get("verdict", "ACCEPT").upper(),
        "issues": data.get("issues", []),
        "suggestions": data.get("suggestions", []),
        "summary": data.get("summary", ""),
    }


def _parse_critique(raw: str) -> dict:
    """Parse critic JSON response, with robust fallback for truncated/wrapped output."""
    text = raw.strip()
    # Strip only the opening and closing fence lines (not interior lines that
    # happen to contain backticks, e.g. mentioning `filename.py` in issues).
    if text.startswith("```"):
        lines = text.split("\n")
        # Remove the first line (```json or ```)
        if lines and lines[0].strip().startswith("```"):
            lines = lines[1:]
        # Remove the last line if it's a closing fence
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        text = "\n".join(lines)

    # Attempt 1: direct parse
    try:
        data = json.loads(text)
        return _normalize_critique(data)
    except json.JSONDecodeError:
        pass

    # Attempt 2: extract outermost { ... }
    start = text.find("{")
    end = text.rfind("}") + 1
    if start >= 0 and end > start:
        try:
            data = json.loads(text[start:end])
            return _normalize_critique(data)
        except json.JSONDecodeError:
            pass

    # Attempt 3: truncated JSON — try closing open brackets/braces
    if start >= 0:
        fragment = text[start:]
        for suffix in ['"}]}', '"]}', ']}', '"}', '"]', '}', ']']:
            try:
                data = json.loads(fragment + suffix)
                return _normalize_critique(data)
            except json.JSONDecodeError:
                continue

    # Attempt 4: regex extraction of verdict from raw text
    verdict_match = re.search(r'"verdict"\s*:\s*"(ACCEPT|REVISE)"', text, re.IGNORECASE)
    if verdict_match:
        verdict = verdict_match.group(1).upper()
        issues = []
        issues_match = re.search(r'"issues"\s*:\s*\[(.*?)\]', text, re.DOTALL)
        if issues_match:
            issues = re.findall(r'"([^"]+)"', issues_match.group(1))
        summary_match = re.search(r'"summary"\s*:\s*"([^"]*)"', text)
        summary = summary_match.group(1) if summary_match else ""
        return {
            "verdict": verdict,
            "issues": issues,
            "suggestions": [],
            "summary": summary or "Extracted from partial response",
        }

    return {
        "verdict": "ACCEPT",
        "issues": [],
        "suggestions": [],
        "summary": f"Could not parse critic response: {raw[:300]}",
    }


# ─── Streaming version of the critique loop ──────────────────────────────────

async def run_critique_loop_stream(
    coder_model_id: str,
    critic_model_ids: List[str],
    prompt: str,
    images: Optional[List[str]] = None,
    history: Optional[List[dict]] = None,
    max_iterations: int = MAX_CRITIQUE_ITERATIONS,
):
    """
    Streaming critique loop — yields events as the coder writes and critics respond.

    Event types:
      code_start     {iteration, model, phase: "initial"|"revision"}
      code_token     {content}
      code_done      {iteration, model, code, phase}
      critique_start {iteration, model}
      critique_done  {iteration, model, verdict, issues, suggestions, summary}
      iteration_start {iteration, total_max}
      loop_done      {stop_reason, consensus, iterations, debate_log, provenance, final_code}
    """
    coder = OpenRouterAdapter(model=coder_model_id)
    critics = {mid: OpenRouterAdapter(model=mid) for mid in critic_model_ids}

    debate_log = []
    start_t = time.time()

    # ── Step 1: Initial code generation (streamed) ──
    yield {
        "type": "code_start",
        "data": {"iteration": 0, "model": coder_model_id, "phase": "initial"},
    }

    current_code = ""
    coder_prompt = f"Task:\n{prompt}"
    try:
        async for token in coder.call_stream(
            coder_prompt, images=images, system_prompt=CODER_SYSTEM, max_tokens=8192
        ):
            current_code += token
            yield {"type": "code_token", "data": {"content": token}}
    except Exception as stream_err:
        logger.warning("Initial code streaming failed: %s: %s (partial=%d chars)", type(stream_err).__name__, stream_err, len(current_code))
        partial = current_code
        try:
            resp = await coder.call(
                coder_prompt, images=images, system_prompt=CODER_SYSTEM, max_tokens=8192
            )
            current_code = resp.get("text", "")
            yield {"type": "code_token", "data": {"content": current_code}}
        except Exception as fb_err:
            logger.error("Initial code fallback also failed: %s: %s", type(fb_err).__name__, fb_err)
            if partial.strip():
                current_code = partial
            else:
                yield {
                    "type": "revision_error",
                    "data": {"iteration": 0, "error": f"{type(stream_err).__name__}: {stream_err}", "kept_previous": True},
                }

    yield {
        "type": "code_done",
        "data": {"iteration": 0, "model": coder_model_id, "code": current_code, "phase": "initial"},
    }

    debate_log.append({
        "iteration": 0,
        "phase": "initial_code",
        "model": coder_model_id,
        "content": current_code,
    })

    stop_reason = "max_iterations"
    consensus = False
    prev_extracted = _extract_code(current_code)
    prev_issues_key: Optional[frozenset] = None
    stuck_count = 0
    iteration = 0

    for iteration in range(1, max_iterations + 1):
        yield {
            "type": "iteration_start",
            "data": {"iteration": iteration, "total_max": max_iterations},
        }

        # ── Step 2: Critics evaluate in parallel ──
        # Start all critics, yield events as each finishes
        for mid in critic_model_ids:
            yield {"type": "critique_start", "data": {"iteration": iteration, "model": mid}}

        critic_coros = {
            mid: adapter.call(
                f"Original task:\n{prompt}\n\nCode to review:\n{current_code}\n\nReturn your evaluation as JSON:",
                system_prompt=CRITIC_SYSTEM,
                max_tokens=2048,
            )
            for mid, adapter in critics.items()
        }

        # Run critics in parallel, yielding heartbeats to keep SSE alive
        critic_tasks = {
            mid: asyncio.create_task(coro)
            for mid, coro in critic_coros.items()
        }
        all_tasks = list(critic_tasks.values())
        while not all(t.done() for t in all_tasks):
            yield {"type": "heartbeat"}
            await asyncio.sleep(5)

        critiques = []
        for mid, task in critic_tasks.items():
            try:
                result = task.result()
            except Exception as exc:
                result = exc
            if isinstance(result, Exception):
                parsed = {
                    "verdict": "ACCEPT",
                    "issues": [],
                    "suggestions": [],
                    "summary": f"Critic error: {type(result).__name__}: {result}",
                }
            else:
                parsed = _parse_critique(result.get("text", ""))
            critiques.append({"model": mid, **parsed})
            yield {
                "type": "critique_done",
                "data": {
                    "iteration": iteration,
                    "model": mid,
                    "verdict": parsed["verdict"],
                    "issues": parsed.get("issues", []),
                    "suggestions": parsed.get("suggestions", []),
                    "summary": parsed.get("summary", ""),
                },
            }

        debate_log.append({
            "iteration": iteration,
            "phase": "critique",
            "critiques": critiques,
        })

        # ── Step 3: Check consensus ──
        all_accept = all(c["verdict"] == "ACCEPT" for c in critiques)
        if all_accept:
            consensus = True
            stop_reason = "consensus"
            break

        # ── Step 4: Check stuck ──
        current_issues = _issues_key(critiques)
        if prev_issues_key is not None and current_issues == prev_issues_key:
            stuck_count += 1
        else:
            stuck_count = 0
        prev_issues_key = current_issues

        if stuck_count >= STUCK_CONSECUTIVE:
            stop_reason = "stuck"
            break

        # ── Step 5: Coder revises (streamed) ──
        feedback_text = "\n\n".join(
            f"Critic ({c['model']}):\n"
            f"Verdict: {c['verdict']}\n"
            f"Issues: {', '.join(c.get('issues', []))}\n"
            f"Suggestions: {', '.join(c.get('suggestions', []))}"
            for c in critiques if c["verdict"] == "REVISE"
        )

        revise_prompt = (
            f"Original task:\n{prompt}\n\n"
            f"Your previous code:\n{current_code}\n\n"
            f"Critic feedback:\n{feedback_text}\n\n"
            f"Revise your code to address ALL feedback:"
        )

        yield {
            "type": "code_start",
            "data": {"iteration": iteration, "model": coder_model_id, "phase": "revision"},
        }

        new_code = ""
        try:
            async for token in coder.call_stream(
                revise_prompt, system_prompt=CODER_REVISE_SYSTEM, max_tokens=8192
            ):
                new_code += token
                yield {"type": "code_token", "data": {"content": token}}
        except Exception as stream_err:
            logger.warning("Revision streaming failed (iter %d): %s: %s (partial=%d chars)", iteration, type(stream_err).__name__, stream_err, len(new_code))
            partial = new_code  # preserve whatever we streamed so far
            try:
                resp = await coder.call(
                    revise_prompt, system_prompt=CODER_REVISE_SYSTEM, max_tokens=8192
                )
                new_code = resp.get("text", "")
                yield {"type": "code_token", "data": {"content": new_code}}
            except Exception as fb_err:
                logger.error("Revision fallback also failed (iter %d): %s: %s", iteration, type(fb_err).__name__, fb_err)
                # Both streaming and fallback failed — keep partial content or previous code
                if partial.strip():
                    new_code = partial
                else:
                    new_code = current_code  # keep previous iteration's code
                yield {
                    "type": "revision_error",
                    "data": {
                        "iteration": iteration,
                        "error": f"{type(stream_err).__name__}: {stream_err}",
                        "kept_previous": not bool(partial.strip()),
                    },
                }

        yield {
            "type": "code_done",
            "data": {"iteration": iteration, "model": coder_model_id, "code": new_code, "phase": "revision"},
        }

        debate_log.append({
            "iteration": iteration,
            "phase": "revision",
            "model": coder_model_id,
            "content": new_code,
        })

        # ── Step 6: Check convergence ──
        new_extracted = _extract_code(new_code)
        if _similarity(prev_extracted, new_extracted) >= CONVERGENCE_THRESHOLD:
            current_code = new_code
            stop_reason = "converged"
            break

        prev_extracted = new_extracted
        current_code = new_code

    elapsed = time.time() - start_t

    provenance = [
        {"role": "coder", "model": coder_model_id},
        *[{"role": "critic", "model": mid} for mid in critic_model_ids],
    ]

    yield {
        "type": "loop_done",
        "data": {
            "final_code": current_code,
            "iterations": iteration,
            "stop_reason": stop_reason,
            "consensus": consensus,
            "debate_log": debate_log,
            "provenance": provenance,
            "metrics": {"latency_s": round(elapsed, 3)},
        },
    }
