# orchestrator/orchestrator.py
"""
Übermensch Orchestrator — LLM-Routed Multi-Model Pipeline.

Two operating modes:

NORMAL MODE (round-based parallel with shared WorldState):
  Round 0: Router decomposes prompt → subtasks → initialises WorldState
  Round 1+: All pending subtasks run IN PARALLEL
             Each model receives:
               • 50% context budget → shared WorldState (what others have done)
               • 50% context budget → own subtask + own prior outputs
  After each round: outputs merged into WorldState
  Repeat until all subtasks complete, then synthesise.

CODE MODE (dialectical critique):
  1. Coder model generates initial code
  2. Critic models evaluate: ACCEPT / REVISE
  3. Coder revises based on feedback
  4. Repeat until consensus, convergence, or stuck
"""

import os
import asyncio
import json
import time
import logging
from typing import Dict, List, Optional, Any
from adapter.openrouter_adapter import OpenRouterAdapter
from router.llm_router import LLMRouter
from orchestrator.critique import run_critique_loop, run_critique_loop_stream
from orchestrator.context_manager import ContextManager, WorldState, SubtaskEntry
from models.registry import get_all_context_windows
import base64

log = logging.getLogger(__name__)

MODEL_TIMEOUT = int(os.environ.get("MODEL_TIMEOUT", "60"))
MAX_ROUNDS = int(os.environ.get("MAX_ROUNDS", "4"))

import re as _re

# Text-based MIME prefixes / extensions that we can decode and inject into prompts
_TEXT_TYPES = {
    "text/", "application/json", "application/xml", "application/javascript",
    "application/typescript", "application/x-python", "application/x-yaml",
    "application/toml", "application/sql", "application/csv",
    "application/x-sh", "application/x-shellscript",
}
_TEXT_EXTENSIONS = {
    ".txt", ".md", ".py", ".js", ".ts", ".jsx", ".tsx", ".html", ".css",
    ".json", ".xml", ".yaml", ".yml", ".toml", ".csv", ".sql", ".sh",
    ".bash", ".java", ".c", ".cpp", ".h", ".rs", ".go", ".rb", ".php",
    ".swift", ".kt", ".r", ".lua", ".pl", ".ini", ".cfg", ".env",
    ".gitignore", ".dockerfile", ".makefile", ".bat", ".ps1", ".log",
}


def _is_text_file(name: str, mime: str) -> bool:
    """Return True if the file is likely a text file we can decode."""
    mime_lower = mime.lower()
    if any(mime_lower.startswith(t) for t in _TEXT_TYPES):
        return True
    ext = os.path.splitext(name)[1].lower()
    return ext in _TEXT_EXTENSIONS


_IMAGE_KEYWORDS = _re.compile(
    r"generat\w*\s+(?:a\s+|an\s+|the\s+)?(?:cute\s+|romantic\s+|funny\s+)?"
    r"(?:image|picture|photo|illustration|drawing|artwork|portrait|diagram)",
    _re.IGNORECASE,
)


def _expects_image(description: str) -> bool:
    """Heuristic: does the subtask description suggest image generation?"""
    return bool(_IMAGE_KEYWORDS.search(description))


def _decode_file_data(data_url: str) -> Optional[bytes]:
    """Decode a base64 data-URL string into raw bytes."""
    try:
        if "," in data_url:
            data_url = data_url.split(",", 1)[1]
        return base64.b64decode(data_url)
    except Exception:
        return None


def build_file_context(files: Optional[List[dict]]) -> str:
    """Build a text block describing attached files for injection into LLM prompts.

    For text files the full content is included.
    For binary files only the name + type is listed.
    """
    if not files:
        return ""
    parts = []
    for f in files:
        name = f.get("name", "file")
        mime = f.get("type", "application/octet-stream")
        data_url = f.get("data", "")
        raw = _decode_file_data(data_url)
        if raw and _is_text_file(name, mime):
            try:
                text = raw.decode("utf-8", errors="replace")
                parts.append(
                    f"### Attached file: `{name}`\n"
                    f"```\n{text}\n```"
                )
            except Exception:
                parts.append(f"### Attached file: `{name}` (binary, {mime})")
        else:
            parts.append(f"### Attached file: `{name}` (binary, {mime}, {f.get('size', '?')} bytes)")
    return "\n\n".join(parts)


def _enrich_prompt(prompt: str, files: Optional[List[dict]]) -> str:
    """Prepend file context to the user prompt if files are present."""
    file_ctx = build_file_context(files)
    if not file_ctx:
        return prompt
    return (
        f"{file_ctx}\n\n"
        "---\n\n"
        "CRITICAL INSTRUCTION — FILE EDITING MODE:\n"
        "The user has attached file(s) above. You MUST output the COMPLETE updated file content "
        "inside a fenced code block with the language and original filename on the opening line.\n"
        "Format: ```language filename.ext\n<full file content>\n```\n"
        "Example: ```python main.py\nprint('hello')\n```\n"
        "Do NOT output the file content as plain text. Always use a fenced code block with the filename.\n\n"
        f"**User request:** {prompt}"
    )

EXECUTOR_SYSTEM_PROMPT = (
    "You are an expert AI assistant working as part of a multi-model team. "
    "A shared WorldState document shows what your teammates have already produced. "
    "Complete ONLY your assigned subtask — don't repeat work already done. "
    "Be precise, self-contained, and build on the shared context where relevant. "
    "If the user has attached files and asks you to write into or modify them, "
    "you MUST output the COMPLETE file content inside a fenced code block with the filename "
    "on the opening line (e.g. ```python main.py). Never output file content as plain text. "
    "IMPORTANT: {word_limit}"
)

def build_executor_prompt(max_words: int) -> str:
    limit_instruction = (
        f"Keep your response under {max_words} words. "
        f"Write a complete, well-structured answer that ends naturally — "
        f"do NOT cut off mid-sentence. Be concise rather than exhaustive."
    )
    return EXECUTOR_SYSTEM_PROMPT.format(word_limit=limit_instruction)


class Orchestrator:
    def __init__(self):
        self.router = LLMRouter()

    async def process(
        self,
        content: str,
        images: Optional[List[str]] = None,
        files: Optional[List[dict]] = None,
        settings: Optional[Dict] = None,
        history: Optional[List[Dict]] = None,
    ) -> Dict[str, Any]:
        settings = settings or {}
        content = _enrich_prompt(content, files)
        code_mode = settings.get("code_mode", False)

        if code_mode:
            return await self._code_mode(content, images, settings, history)
        else:
            return await self._normal_mode(content, images, settings, history)

    async def process_stream(
        self,
        content: str,
        images: Optional[List[str]] = None,
        files: Optional[List[dict]] = None,
        settings: Optional[Dict] = None,
        history: Optional[List[Dict]] = None,
    ):
        """Async generator yielding SSE event dicts during orchestration.

        Event types:
            status   – phase indicator (routing / executing / synthesizing)
            routing  – routing plan data
            subtask  – subtask completion info (after each round)
            token    – streaming token from synthesis
            meta     – final metadata (routing_plan, provenance, debate_log, metrics)
            done     – processing complete, includes full result for DB storage
            error    – error message
        """
        settings = settings or {}
        content = _enrich_prompt(content, files)
        code_mode = settings.get("code_mode", False)

        if code_mode:
            async for event in self._code_mode_stream(
                content, images, settings, history
            ):
                yield event
        else:
            async for event in self._normal_mode_stream(
                content, images, settings, history
            ):
                yield event

    # ─── Normal Mode (Streaming) ──────────────────────────────────────────────

    async def _normal_mode_stream(self, prompt, images, settings, history):
        """Normal mode with streaming events."""
        start = time.time()

        yield {"type": "status", "phase": "routing"}

        selected = settings.get("selected_models", [])
        if not selected:
            yield {"type": "error", "message": "No models selected."}
            return

        available = selected
        max_words = settings.get("max_words", 500)

        router_model = settings.get("router_model")
        router = LLMRouter(model=router_model) if router_model else self.router
        routing_plan = await router.route(prompt, available, "manual", max_words=max_words)
        subtasks = routing_plan.get("subtasks", [])

        valid_ids = {m["id"] for m in available}
        for st in subtasks:
            if (
                st["assigned_model"] == "__fallback__"
                or st["assigned_model"] not in valid_ids
            ):
                st["assigned_model"] = available[0]["id"]

        yield {
            "type": "routing",
            "data": {
                "analysis": routing_plan.get("analysis", ""),
                "strategy": routing_plan.get("strategy", "parallel_rounds"),
                "notes": routing_plan.get("notes", ""),
                "router_raw": routing_plan.get("router_raw", ""),
                "subtasks": [
                    {
                        "id": st["id"],
                        "model": st["assigned_model"],
                        "reason": st.get("reason", st.get("description", "")),
                        "description": st.get("description", ""),
                        "max_words": st.get("max_words"),
                    }
                    for st in subtasks
                ],
            },
        }

        yield {"type": "status", "phase": "executing"}

        world = WorldState(
            objective=prompt,
            overall_plan=(
                f"Analysis: {routing_plan.get('analysis', '')}\n"
                f"Strategy: {routing_plan.get('strategy', 'sequential')}\n"
                f"Notes: {routing_plan.get('notes', '')}"
            ),
            subtasks=[
                SubtaskEntry(
                    subtask_id=st["id"],
                    assigned_model=st["assigned_model"],
                    description=st["description"],
                )
                for st in subtasks
            ],
        )

        own_histories: Dict[str, List[dict]] = {
            st["id"]: [] for st in subtasks
        }
        ctx_windows = await get_all_context_windows()
        ctx = ContextManager(world, context_windows=ctx_windows)
        provenance = []
        round_num = 0

        for round_num in range(1, MAX_ROUNDS + 1):
            world.round = round_num
            pending = [st for st in world.subtasks if st.status == "pending"]
            if not pending:
                break

            for st in pending:
                st.status = "in_progress"

            event_queue: asyncio.Queue = asyncio.Queue()

            async def execute_subtask_streaming(
                subtask_entry: SubtaskEntry, _round=round_num
            ):
                # Per-subtask word/token limit from router
                st_plan = next(
                    (st for st in subtasks if st["id"] == subtask_entry.subtask_id),
                    {},
                )
                st_max_words = st_plan.get("max_words", max_words)
                st_max_tokens = int(st_max_words * 2)  # Safety net — model is instructed via prompt
                # File-editing tasks need much more tokens — the entire file must fit in the output
                if "### Attached file:" in prompt:
                    st_max_tokens = max(st_max_tokens, 4096)

                messages = ctx.build_messages(
                    model_id=subtask_entry.assigned_model,
                    subtask_id=subtask_entry.subtask_id,
                    subtask_description=subtask_entry.description,
                    own_history=own_histories[subtask_entry.subtask_id],
                    user_prompt=prompt,
                    system_prompt=build_executor_prompt(st_max_words),
                )
                adapter = self._get_adapter(subtask_entry.assigned_model)
                output = ""
                usage = {}
                gen_images = []

                # Build WorldState snapshot for this agent's context view
                world_snapshot = world.render(exclude_subtask_id=subtask_entry.subtask_id)

                await event_queue.put({
                    "type": "agent_start",
                    "data": {
                        "subtask_id": subtask_entry.subtask_id,
                        "model": subtask_entry.assigned_model,
                        "round": _round,
                        "max_words": st_max_words,
                        "world_context": world_snapshot,
                        "reason": next(
                            (
                                st.get("reason", st.get("description", ""))
                                for st in subtasks
                                if st["id"] == subtask_entry.subtask_id
                            ),
                            "",
                        ),
                    },
                })

                try:
                    stream_images: list = []
                    async for token in adapter.call_stream(
                        prompt="",
                        images=images if _round == 1 else None,
                        max_tokens=st_max_tokens,
                        timeout=MODEL_TIMEOUT,
                        messages=messages,
                        image_collector=stream_images,
                    ):
                        output += token
                        await event_queue.put({
                            "type": "agent_token",
                            "data": {
                                "subtask_id": subtask_entry.subtask_id,
                                "content": token,
                            },
                        })
                    # Capture any images found during streaming
                    if stream_images:
                        gen_images = stream_images

                    # If no images captured during streaming but the task likely expects images,
                    # retry with non-streaming call to get multimodal response
                    if not gen_images and _expects_image(subtask_entry.description):
                        try:
                            img_resp = await asyncio.wait_for(
                                adapter.call(
                                    prompt="",
                                    images=images if _round == 1 else None,
                                    max_tokens=st_max_tokens,
                                    timeout=MODEL_TIMEOUT,
                                    messages=messages,
                                ),
                                timeout=MODEL_TIMEOUT + 10,
                            )
                            gen_images = img_resp.get("images", [])
                        except Exception:
                            pass  # Image retry failed — continue without images
                except Exception:
                    # Fallback to non-streaming call
                    try:
                        resp = await asyncio.wait_for(
                            adapter.call(
                                prompt="",
                                images=images if _round == 1 else None,
                                max_tokens=st_max_tokens,
                                timeout=MODEL_TIMEOUT,
                                messages=messages,
                            ),
                            timeout=MODEL_TIMEOUT + 10,
                        )
                        output = resp.get("text", "[No output]")
                        usage = resp.get("usage", {})
                        gen_images = resp.get("images", [])
                        await event_queue.put({
                            "type": "agent_token",
                            "data": {
                                "subtask_id": subtask_entry.subtask_id,
                                "content": output,
                            },
                        })
                    except Exception as e:
                        output = f"[Error: {e}]"
                        await event_queue.put({
                            "type": "agent_token",
                            "data": {
                                "subtask_id": subtask_entry.subtask_id,
                                "content": output,
                            },
                        })

                await event_queue.put({
                    "type": "agent_done",
                    "data": {
                        "subtask_id": subtask_entry.subtask_id,
                        "model": subtask_entry.assigned_model,
                        "round": _round,
                        "images": gen_images,
                    },
                })
                return subtask_entry, output, usage, world_snapshot, gen_images

            # Launch all subtasks in parallel
            tasks = [
                asyncio.create_task(execute_subtask_streaming(st))
                for st in pending
            ]

            # Yield events from queue while tasks run
            done_agents = 0
            while done_agents < len(pending):
                try:
                    event = await asyncio.wait_for(
                        event_queue.get(), timeout=MODEL_TIMEOUT + 15
                    )
                    if event["type"] == "agent_done":
                        done_agents += 1
                    yield event
                except asyncio.TimeoutError:
                    break

            # Collect results
            results = await asyncio.gather(*tasks, return_exceptions=True)

            for res in results:
                if isinstance(res, Exception):
                    continue
                subtask_entry, output, usage, world_snapshot, agent_images = res
                # Append generated images as markdown into output for synthesis
                if agent_images:
                    for idx, img_url in enumerate(agent_images):
                        output += f"\n\n![Generated image {idx+1}]({img_url})"
                world.update_subtask(
                    subtask_entry.subtask_id, output, "complete"
                )
                own_histories[subtask_entry.subtask_id].append(
                    {"role": "assistant", "content": output}
                )
                provenance.append(
                    {
                        "subtask_id": subtask_entry.subtask_id,
                        "model": subtask_entry.assigned_model,
                        "round": round_num,
                        "reason": next(
                            (
                                st.get("reason", "")
                                for st in subtasks
                                if st["id"] == subtask_entry.subtask_id
                            ),
                            "",
                        ),
                        "output": output,
                        "usage": usage,
                        "images": agent_images,
                        "world_context": world_snapshot,
                        "context_budget": ctx.token_usage_report(
                            subtask_entry.assigned_model,
                            subtask_entry.subtask_id,
                        ),
                    }
                )

            flagged_ids = await self._check_coherence(world, round_num)
            for flag_id in flagged_ids:
                for st in world.subtasks:
                    if st.subtask_id == flag_id:
                        st.status = "pending"
                        st.description += (
                            f"\n\n[COHERENCE FEEDBACK - Round {round_num}]: "
                            "Your previous output was flagged as off-track. "
                            "Re-read the WorldState carefully and align "
                            "your work with the plan and other models' outputs."
                        )
                        break

        # ── Synthesis (streamed) ──
        yield {"type": "status", "phase": "synthesizing"}

        completed = [st for st in world.subtasks if st.status == "complete"]
        final_text = ""
        synth_model = None
        synth_max_tokens = int(max_words * 2)  # Safety net — model instructed via prompt

        if len(completed) == 1:
            final_text = completed[0].output
            yield {"type": "synth_start", "data": {"model": None, "single_agent": True}}
            yield {"type": "token", "content": final_text}
            yield {"type": "synth_done"}
        else:
            synth_model = available[0]["id"]
            synth_adapter = self._get_adapter(synth_model)

            all_outputs = "\n\n---\n\n".join(
                f"[{st.assigned_model} — {st.subtask_id}]:\n{st.output}"
                for st in completed
            )
            _has_files_s = "### Attached file:" in prompt
            file_preserve_s = (
                "\nIMPORTANT: If any expert output contains fenced code blocks with filenames "
                "(e.g. ```python filename.py), you MUST preserve those code blocks exactly as-is "
                "in your unified answer. Do NOT convert file content into plain text.\n"
            ) if _has_files_s else ""
            if _has_files_s:
                synth_max_tokens = max(synth_max_tokens, 4096)

            # Check if any expert output contains generated images
            _has_images_s = any("![Generated image" in st.output for st in completed)
            image_preserve_s = (
                "\nIMPORTANT: If any expert output contains image markdown (e.g. ![Generated image 1](url)), "
                "you MUST include those EXACT image markdown lines in your unified answer. "
                "Do NOT remove, rewrite, or describe images — include the markdown as-is.\n"
            ) if _has_images_s else ""

            synth_prompt = (
                f"Multiple expert AI models have each completed a part of the user's request.\n"
                f"Combine their outputs into ONE final, coherent, well-structured response.\n"
                f"Remove redundancy, keep all substance.\n"
                f"{file_preserve_s}"
                f"{image_preserve_s}"
                f"IMPORTANT: Keep the final answer under {max_words} words.\n\n"
                f"User's original question: {prompt}\n\n"
                f"Expert outputs:\n{all_outputs}\n\n"
                f"Unified final answer:"
            )
            yield {"type": "synth_start", "data": {"model": synth_model, "prompt": synth_prompt}}
            try:
                async for token in synth_adapter.call_stream(
                    synth_prompt, max_tokens=synth_max_tokens, timeout=MODEL_TIMEOUT
                ):
                    final_text += token
                    yield {"type": "token", "content": token}
            except Exception:
                # Fallback to non-streaming
                try:
                    synth_resp = await asyncio.wait_for(
                        synth_adapter.call(
                            synth_prompt,
                            max_tokens=synth_max_tokens,
                            timeout=MODEL_TIMEOUT,
                        ),
                        timeout=MODEL_TIMEOUT + 10,
                    )
                    final_text = synth_resp.get("text", all_outputs)
                except Exception:
                    final_text = "\n\n".join(
                        st.output for st in completed
                    )
                yield {"type": "token", "content": final_text}
            yield {"type": "synth_done"}

        elapsed = time.time() - start
        result = {
            "content": final_text,
            "routing_plan": {
                "analysis": routing_plan.get("analysis", ""),
                "strategy": routing_plan.get("strategy", "parallel_rounds"),
                "notes": routing_plan.get("notes", ""),
                "router_model": self.router.model,
                "router_usage": routing_plan.get("router_usage", {}),
                "router_raw": routing_plan.get("router_raw", ""),
                "synth_model": synth_model if len(completed) > 1 else None,
                "rounds_used": round_num,
            },
            "provenance": provenance,
            "debate_log": [],
            "metrics": {
                "latency_s": round(elapsed, 3),
                "subtask_count": len(subtasks),
                "rounds": round_num,
                "models_used": list(
                    {st.assigned_model for st in world.subtasks}
                ),
            },
        }

        yield {"type": "meta", "data": result}
        yield {"type": "done"}

    # ─── Code Mode (Streaming) ────────────────────────────────────────────────

    async def _code_mode_stream(self, prompt, images, settings, history):
        """Code mode with full live streaming of critique loop events."""
        start = time.time()
        CODE_MAX_TOKENS = 8192

        selected = settings.get("selected_models", [])
        coder_id = settings.get("coder_model")

        if not selected:
            yield {"type": "error", "message": "No models selected."}
            return

        model_ids = [m["id"] for m in selected]
        if not coder_id or coder_id not in model_ids:
            coder_id = model_ids[0]
        critic_ids = [mid for mid in model_ids if mid != coder_id]

        yield {
            "type": "routing",
            "data": {
                "analysis": f"Code mode: coder={coder_id}, critics={critic_ids}",
                "strategy": "dialectical_critique",
            },
        }
        yield {"type": "status", "phase": "executing"}

        if critic_ids:
            # Stream the entire critique loop — forward all events
            loop_result = None
            last_code_content = ""
            try:
                async for event in run_critique_loop_stream(
                    coder_model_id=coder_id,
                    critic_model_ids=critic_ids,
                    prompt=prompt,
                    images=images,
                    history=history,
                ):
                    if event["type"] == "loop_done":
                        loop_result = event["data"]
                    else:
                        # Track the latest code content for crash recovery
                        if event.get("type") == "code_done":
                            last_code_content = event.get("data", {}).get("code", last_code_content)
                        elif event.get("type") == "code_token":
                            pass  # tokens stream to frontend incrementally
                        yield event
            except Exception as loop_err:
                # Critique loop crashed — send error event but preserve content
                yield {
                    "type": "revision_error",
                    "data": {"error": f"{type(loop_err).__name__}: {loop_err}"},
                }

            if loop_result:
                final_text = loop_result["final_code"]
                debate_log = loop_result["debate_log"]
                prov = loop_result["provenance"]
                consensus = loop_result["consensus"]
                iterations = loop_result["iterations"]
                stop_reason = loop_result.get("stop_reason", "unknown")
            else:
                # loop_done was never received — use best available content
                final_text = last_code_content or ""
                debate_log = []
                prov = [{"role": "coder", "model": coder_id}]
                consensus = False
                iterations = 0
                stop_reason = "error"
        else:
            # Single model — stream coder output directly
            yield {
                "type": "code_start",
                "data": {"iteration": 0, "model": coder_id, "phase": "initial"},
            }
            adapter = self._get_adapter(coder_id)
            final_text = ""
            try:
                async for token in adapter.call_stream(
                    f"Write code for:\n{prompt}",
                    images=images,
                    system_prompt="You are an expert programmer. Write clean, correct code.",
                    max_tokens=CODE_MAX_TOKENS,
                ):
                    final_text += token
                    yield {"type": "code_token", "data": {"content": token}}
            except Exception:
                resp = await adapter.call(
                    f"Write code for:\n{prompt}",
                    images=images,
                    system_prompt="You are an expert programmer. Write clean, correct code.",
                    max_tokens=CODE_MAX_TOKENS,
                )
                final_text = resp.get("text", "")
                yield {"type": "code_token", "data": {"content": final_text}}

            yield {
                "type": "code_done",
                "data": {"iteration": 0, "model": coder_id, "code": final_text, "phase": "initial"},
            }
            debate_log = []
            prov = [{"role": "coder", "model": coder_id}]
            consensus = True
            iterations = 0
            stop_reason = "single_model"

        yield {"type": "status", "phase": "synthesizing"}

        # Stream the final content for the main message area
        chunk_size = 12
        for i in range(0, len(final_text), chunk_size):
            yield {"type": "token", "content": final_text[i : i + chunk_size]}

        elapsed = time.time() - start
        full_result = {
            "content": final_text,
            "routing_plan": {
                "analysis": f"Code mode: coder={coder_id}, critics={critic_ids}",
                "strategy": "dialectical_critique",
                "notes": f"Stop reason: {stop_reason}",
            },
            "provenance": prov,
            "debate_log": debate_log,
            "metrics": {
                "latency_s": round(elapsed, 3),
                "iterations": iterations,
                "consensus": consensus,
                "stop_reason": stop_reason,
                "coder": coder_id,
                "critics": critic_ids,
            },
        }

        yield {"type": "meta", "data": full_result}
        yield {"type": "done"}

    # ─── Normal Mode ──────────────────────────────────────────────────────────

    async def _normal_mode(
        self, prompt: str, images, settings: Dict, history
    ) -> Dict[str, Any]:
        """Round-based parallel execution with shared WorldState context."""
        start = time.time()

        selected = settings.get("selected_models", [])
        if not selected:
            raise ValueError(
                "No models selected. Please pick 1–5 models before sending a message."
            )
        available = selected

        # ── Round 0: Route and build WorldState ──
        router_model = settings.get("router_model")
        max_words = settings.get("max_words", 500)
        router = LLMRouter(model=router_model) if router_model else self.router
        routing_plan = await router.route(prompt, available, "manual", max_words=max_words)
        subtasks = routing_plan.get("subtasks", [])

        valid_ids = {m["id"] for m in available}
        for st in subtasks:
            if st["assigned_model"] == "__fallback__" or st["assigned_model"] not in valid_ids:
                st["assigned_model"] = available[0]["id"]

        world = WorldState(
            objective=prompt,
            overall_plan=(
                f"Analysis: {routing_plan.get('analysis', '')}\n"
                f"Strategy: {routing_plan.get('strategy', 'sequential')}\n"
                f"Notes: {routing_plan.get('notes', '')}"
            ),
            subtasks=[
                SubtaskEntry(
                    subtask_id=st["id"],
                    assigned_model=st["assigned_model"],
                    description=st["description"],
                )
                for st in subtasks
            ],
        )

        # Per-model own-history (grows each round if a model has >1 subtask)
        own_histories: Dict[str, List[dict]] = {st["id"]: [] for st in subtasks}

        ctx_windows = await get_all_context_windows()
        ctx = ContextManager(world, context_windows=ctx_windows)
        provenance = []
        round_num = 0

        # ── Execution rounds ──
        for round_num in range(1, MAX_ROUNDS + 1):
            world.round = round_num
            pending = [st for st in world.subtasks if st.status == "pending"]
            if not pending:
                break

            # Mark all as in-progress
            for st in pending:
                st.status = "in_progress"

            # Build tasks for parallel execution
            async def execute_subtask(subtask_entry: SubtaskEntry):
                st_plan = next((st for st in subtasks if st["id"] == subtask_entry.subtask_id), {})
                st_max_words = st_plan.get("max_words", max_words)
                st_max_tokens = int(st_max_words * 2)  # Safety net — model instructed via prompt
                # File-editing tasks need much more tokens — the entire file must fit in the output
                if "### Attached file:" in prompt:
                    st_max_tokens = max(st_max_tokens, 4096)

                # Capture WorldState snapshot before this agent runs
                world_snapshot = world.render(exclude_subtask_id=subtask_entry.subtask_id)

                messages = ctx.build_messages(
                    model_id=subtask_entry.assigned_model,
                    subtask_id=subtask_entry.subtask_id,
                    subtask_description=subtask_entry.description,
                    own_history=own_histories[subtask_entry.subtask_id],
                    user_prompt=prompt,
                    system_prompt=build_executor_prompt(st_max_words),
                )

                adapter = self._get_adapter(subtask_entry.assigned_model)
                try:
                    resp = await asyncio.wait_for(
                        adapter.call(
                            prompt="",  # prompt is inside messages
                            images=images if round_num == 1 else None,
                            max_tokens=st_max_tokens,
                            timeout=MODEL_TIMEOUT,
                            messages=messages,
                        ),
                        timeout=MODEL_TIMEOUT + 10,
                    )
                    output = resp.get("text", "[No output]")
                    usage = resp.get("usage", {})
                    gen_images = resp.get("images", [])
                except Exception as e:
                    output = f"[Error: {e}]"
                    usage = {}
                    gen_images = []

                if gen_images:
                    for idx, img_url in enumerate(gen_images):
                        output += f"\n\n![Generated image {idx+1}]({img_url})"

                return subtask_entry, output, usage, world_snapshot

            # Run all pending subtasks in parallel
            results = await asyncio.gather(
                *[execute_subtask(st) for st in pending],
                return_exceptions=False,
            )

            # Merge results into WorldState and own histories
            for subtask_entry, output, usage, world_snapshot in results:
                world.update_subtask(subtask_entry.subtask_id, output, "complete")
                own_histories[subtask_entry.subtask_id].append(
                    {"role": "assistant", "content": output}
                )
                provenance.append({
                    "subtask_id": subtask_entry.subtask_id,
                    "model": subtask_entry.assigned_model,
                    "round": round_num,
                    "reason": next(
                        (st.get("reason", "") for st in subtasks
                         if st["id"] == subtask_entry.subtask_id),
                        "",
                    ),
                    "output": output,
                    "usage": usage,
                    "world_context": world_snapshot,
                    "context_budget": ctx.token_usage_report(
                        subtask_entry.assigned_model, subtask_entry.subtask_id
                    ),
                })

            # ── Coherence audit — re-queue off-track subtasks ──
            flagged_ids = await self._check_coherence(world, round_num)
            for flag_id in flagged_ids:
                for st in world.subtasks:
                    if st.subtask_id == flag_id:
                        st.status = "pending"
                        st.description += (
                            f"\n\n[COHERENCE FEEDBACK - Round {round_num}]: "
                            "Your previous output was flagged as off-track. "
                            "Re-read the WorldState carefully and align "
                            "your work with the plan and other models' outputs."
                        )
                        break

        # ── Synthesis ──
        completed = [st for st in world.subtasks if st.status == "complete"]
        synth_model = None

        if len(completed) == 1:
            final_text = completed[0].output
        else:
            synth_model = available[0]["id"]
            synth_adapter = self._get_adapter(synth_model)

            all_outputs = "\n\n---\n\n".join(
                f"[{st.assigned_model} — {st.subtask_id}]:\n{st.output}"
                for st in completed
            )
            synth_max_tokens = int(max_words * 2)  # Safety net — model instructed via prompt

            _has_files_ns = "### Attached file:" in prompt
            file_preserve_ns = (
                "\nIMPORTANT: If any expert output contains fenced code blocks with filenames "
                "(e.g. ```python filename.py), you MUST preserve those code blocks exactly as-is "
                "in your unified answer. Do NOT convert file content into plain text.\n"
            ) if _has_files_ns else ""
            if _has_files_ns:
                synth_max_tokens = max(synth_max_tokens, 4096)

            _has_images_ns = any("![Generated image" in st.output for st in completed)
            image_preserve_ns = (
                "\nIMPORTANT: If any expert output contains image markdown (e.g. ![Generated image 1](url)), "
                "you MUST include those EXACT image markdown lines in your unified answer. "
                "Do NOT remove, rewrite, or describe images — include the markdown as-is.\n"
            ) if _has_images_ns else ""

            synth_prompt = (
                f"Multiple expert AI models have each completed a part of the user's request.\n"
                f"Combine their outputs into ONE final, coherent, well-structured response.\n"
                f"Remove redundancy, keep all substance.\n"
                f"{file_preserve_ns}"
                f"{image_preserve_ns}"
                f"IMPORTANT: Keep the final answer under {max_words} words.\n\n"
                f"User's original question: {prompt}\n\n"
                f"Expert outputs:\n{all_outputs}\n\n"
                f"Unified final answer:"
            )
            try:
                synth_resp = await asyncio.wait_for(
                    synth_adapter.call(synth_prompt, max_tokens=synth_max_tokens, timeout=MODEL_TIMEOUT),
                    timeout=MODEL_TIMEOUT + 10,
                )
                final_text = synth_resp.get("text", all_outputs)
            except Exception:
                final_text = "\n\n".join(st.output for st in completed)

        elapsed = time.time() - start
        return {
            "content": final_text,
            "routing_plan": {
                "analysis": routing_plan.get("analysis", ""),
                "strategy": routing_plan.get("strategy", "parallel_rounds"),
                "notes": routing_plan.get("notes", ""),
                "router_model": self.router.model,
                "router_usage": routing_plan.get("router_usage", {}),
                "router_raw": routing_plan.get("router_raw", ""),
                "synth_model": synth_model,
                "rounds_used": round_num,
            },
            "provenance": provenance,
            "debate_log": [],
            "metrics": {
                "latency_s": round(elapsed, 3),
                "subtask_count": len(subtasks),
                "rounds": round_num,
                "models_used": list({st.assigned_model for st in world.subtasks}),
            },
        }


    # ─── Code Mode ────────────────────────────────────────────────────────────

    async def _code_mode(
        self, prompt: str, images, settings: Dict, history
    ) -> Dict[str, Any]:
        """Dialectical critique loop — one coder, others critique."""
        start = time.time()
        # max_words does not apply in code mode — use a fixed generous cap
        CODE_MAX_TOKENS = 8192

        selected = settings.get("selected_models", [])
        coder_id = settings.get("coder_model")

        if not selected:
            raise ValueError(
                "No models selected. Please pick 1–5 models before sending a message."
            )
        models = selected

        model_ids = [m["id"] for m in models]

        if not coder_id or coder_id not in model_ids:
            coder_id = model_ids[0]

        critic_ids = [mid for mid in model_ids if mid != coder_id]

        if critic_ids:
            result = await run_critique_loop(
                coder_model_id=coder_id,
                critic_model_ids=critic_ids,
                prompt=prompt,
                images=images,
                history=history,
            )
            final_text = result["final_code"]
            debate_log = result["debate_log"]
            provenance = result["provenance"]
            consensus = result["consensus"]
            iterations = result["iterations"]
            stop_reason = result.get("stop_reason", "unknown")
        else:
            adapter = self._get_adapter(coder_id)
            resp = await adapter.call(
                f"Write code for:\n{prompt}",
                images=images,
                system_prompt="You are an expert programmer. Write clean, correct code.",
                max_tokens=CODE_MAX_TOKENS,
            )
            final_text = resp.get("text", "")
            debate_log = []
            provenance = [{"role": "coder", "model": coder_id}]
            consensus = True
            iterations = 0
            stop_reason = "single_model"

        elapsed = time.time() - start
        return {
            "content": final_text,
            "routing_plan": {
                "analysis": f"Code mode: coder={coder_id}, critics={critic_ids}",
                "strategy": "dialectical_critique",
                "notes": f"Stop reason: {stop_reason}",
            },
            "provenance": provenance,
            "debate_log": debate_log,
            "metrics": {
                "latency_s": round(elapsed, 3),
                "iterations": iterations,
                "consensus": consensus,
                "stop_reason": stop_reason,
                "coder": coder_id,
                "critics": critic_ids,
            },
        }

    # ─── Helpers ──────────────────────────────────────────────────────────────

    async def _check_coherence(
        self, world: WorldState, round_num: int
    ) -> List[str]:
        """
        Post-round coherence audit.

        Uses the router model (cheap/fast) to review all outputs from this
        round and flag any that are off-track. Returns subtask_ids to redo.
        """
        just_completed = [
            st for st in world.subtasks
            if st.status == "complete" and st.round_completed == round_num
        ]
        if len(just_completed) <= 1:
            return []  # Single output — nothing to cross-check

        outputs_text = "\n\n".join(
            f"[{st.subtask_id}] ({st.assigned_model})\n"
            f"Task: {st.description}\n"
            f"Output:\n{st.output[:2000]}"
            for st in just_completed
        )

        audit_prompt = (
            "You are a coherence auditor for a multi-model AI system. "
            "Multiple AI models have each completed a subtask as part of a "
            "larger plan. Review their outputs and determine if any model "
            "has gone off-track — producing output that contradicts the plan, "
            "ignores what others have done, or is irrelevant to the objective.\n\n"
            f"Objective: {world.objective}\n\n"
            f"Plan:\n{world.overall_plan}\n\n"
            f"Outputs this round:\n{outputs_text}\n\n"
            "Respond with ONLY a JSON object:\n"
            '{"coherent": true, "flagged": []}\n'
            "OR\n"
            '{"coherent": false, "flagged": [{"subtask_id": "...", "issue": "brief reason"}]}\n'
            "Only flag outputs that are genuinely off-track. "
            "Minor style differences are fine."
        )

        adapter = self._get_adapter(self.router.model)
        try:
            resp = await asyncio.wait_for(
                adapter.call(audit_prompt, max_tokens=1024, timeout=30),
                timeout=40,
            )
            text = resp.get("text", "")
            start = text.find("{")
            end = text.rfind("}") + 1
            if start >= 0 and end > start:
                result = json.loads(text[start:end])
                if not result.get("coherent", True):
                    flagged = [
                        f["subtask_id"]
                        for f in result.get("flagged", [])
                        if isinstance(f, dict) and "subtask_id" in f
                    ]
                    if flagged:
                        log.info(
                            "Coherence audit round %d flagged: %s",
                            round_num,
                            flagged,
                        )
                    return flagged
        except Exception as e:
            log.warning("Coherence check failed (non-fatal): %s", e)

        return []

    def _get_adapter(self, model_id: str):
        """Create an OpenRouter adapter for the given model."""
        return OpenRouterAdapter(model=model_id)
