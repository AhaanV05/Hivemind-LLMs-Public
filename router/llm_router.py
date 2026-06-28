# router/llm_router.py
"""
LLM-based Router for Übermensch.

Uses a lightweight LLM (Llama via OpenRouter) to:
  - Analyze the user's prompt
  - Decompose into subtasks (if complex)
  - Assign each subtask to the best expert model
  - In AUTO mode: also pick which models to use and how many (1-5)

Supports dynamic model pools — the router adapts to whatever
models the user has selected or are available.
"""

import json
import os
from typing import List, Dict, Any, Optional
from adapter.openrouter_adapter import OpenRouterAdapter

ROUTER_MODEL = os.environ.get(
    "ROUTER_MODEL", "google/gemma-4-31b-it"
)

ROUTER_SYSTEM_PROMPT = """\
You are the routing brain of Übermensch, a multi-LLM orchestration system.

Your job: analyze the user's prompt, decide how to decompose it, and assign \
each piece to the best available model.

## Available Models
{model_registry}

## Mode: {mode}
{mode_instructions}

## Word Budget
The user has set a maximum output length of **{max_words} words** total.
You MUST distribute this word budget across subtasks so the combined output \
stays within the limit. Assign a `max_words` field to each subtask.
The sum of all subtask `max_words` must NOT exceed {max_words}.

## Routing Criteria (priority order)
1. **Capability Match** — pick the model whose strengths best fit the subtask.
2. **Token Efficiency** — don't waste expensive models on trivial subtasks.
3. **Speed** — prefer faster models for straightforward tasks.
4. **Load Balancing** — spread work across models when tasks are similar.

## Rules
- Be UNBIASED. Do not default to one model.
- Simple prompts → ONE subtask. Do NOT over-split.
- Complex multi-part prompts → split into clear subtasks (max 5).
- Each subtask description must be self-contained with enough context.
- Strategy should be "sequential" so each model can see previous outputs.
- If a subtask builds on another's output, set strategy to "sequential".

## Output — Return ONLY this JSON (no markdown fences, no extra text):
{{
  "analysis": "One-line summary of what the prompt asks",
  "subtasks": [
    {{
      "id": "subtask_001",
      "description": "Self-contained task description",
      "assigned_model": "<model_id from the list above>",
      "reason": "Why this model was chosen",
      "priority": 1,
      "max_words": <word budget for this subtask>
    }}
  ],
  "strategy": "sequential",
  "notes": "Any assembly instructions for the final answer"
}}
"""

AUTO_MODE_INSTRUCTIONS = """\
AUTO mode: You choose which models to use (1 to 5 max) from the available list. \
Pick only the models you actually need — don't use more than necessary. \
For a simple question, ONE model is fine."""

MANUAL_MODE_INSTRUCTIONS = """\
MANUAL mode: The user has pre-selected the models below. \
Assign subtasks ONLY to these models. Use as many or as few as needed."""


class LLMRouter:
    """Routes prompts to expert models using a lightweight LLM."""

    def __init__(self, model: str = None):
        self.model = model or ROUTER_MODEL
        self.adapter = OpenRouterAdapter(model=self.model)

    async def route(
        self,
        user_prompt: str,
        available_models: List[Dict],
        mode: str = "auto",
        max_words: int = 500,
    ) -> Dict[str, Any]:
        """
        Route a user prompt to expert models.

        Args:
            user_prompt: The raw user prompt.
            available_models: List of model dicts with at least 'id' and 'name'.
            mode: 'auto' (router picks models) or 'manual' (user pre-selected).
            max_words: Maximum total word budget for the output.

        Returns:
            Routing plan dict with subtasks, strategy, etc.
        """
        if not available_models:
            return self._fallback_plan(user_prompt, error="No models available")

        mode_instructions = (
            AUTO_MODE_INSTRUCTIONS if mode == "auto" else MANUAL_MODE_INSTRUCTIONS
        )
        registry_str = json.dumps(
            [{"id": m["id"], "name": m.get("name", m["id"]),
              "strengths": m.get("strengths", [])}
             for m in available_models],
            indent=2,
        )
        system_prompt = ROUTER_SYSTEM_PROMPT.format(
            model_registry=registry_str,
            mode=mode.upper(),
            mode_instructions=mode_instructions,
            max_words=max_words,
        )

        full_prompt = (
            f"{system_prompt}\n\n"
            f"## User Prompt\n{user_prompt}\n\n"
            f"Return ONLY the JSON routing plan:"
        )

        try:
            response = await self.adapter.call(
                full_prompt, max_tokens=1024, timeout=25
            )
            raw_text = response.get("text", "")
            plan = self._parse_routing_plan(raw_text, available_models)
            plan["router_usage"] = response.get("usage", {})
            plan["router_raw"] = raw_text  # expose raw reasoning to frontend
            return plan
        except Exception as e:
            return self._fallback_plan(user_prompt, error=str(e))

    def _parse_routing_plan(
        self, raw_text: str, available_models: List[Dict]
    ) -> Dict[str, Any]:
        text = raw_text.strip()
        if text.startswith("```"):
            lines = text.split("\n")
            lines = [l for l in lines if not l.strip().startswith("```")]
            text = "\n".join(lines)

        try:
            plan = json.loads(text)
        except json.JSONDecodeError:
            start = text.find("{")
            end = text.rfind("}") + 1
            if start >= 0 and end > start:
                plan = json.loads(text[start:end])
            else:
                raise ValueError(f"Router returned non-JSON: {raw_text[:300]}")

        if "subtasks" not in plan or not isinstance(plan["subtasks"], list):
            raise ValueError("Routing plan missing 'subtasks' list")

        valid_ids = {m["id"] for m in available_models}
        default_id = available_models[0]["id"]

        for task in plan["subtasks"]:
            if "assigned_model" not in task:
                task["assigned_model"] = default_id
            elif task["assigned_model"] not in valid_ids:
                task["assigned_model"] = default_id

        plan.setdefault("strategy", "sequential")
        return plan

    def _fallback_plan(self, prompt: str, error: str = "") -> Dict[str, Any]:
        return {
            "analysis": f"Fallback — router error: {error[:120]}",
            "subtasks": [
                {
                    "id": "subtask_001",
                    "description": prompt,
                    "assigned_model": "__fallback__",
                    "reason": f"Fallback: {error[:80]}",
                    "priority": 5,
                }
            ],
            "strategy": "sequential",
            "notes": "Single-model fallback",
            "router_usage": {},
        }
