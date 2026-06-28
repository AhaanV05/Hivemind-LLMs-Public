# orchestrator/context_manager.py
"""
Context Window Manager for Übermensch multi-LLM orchestration.

Enforces a 50/50 token budget split per model call:
  - 50% for the model's own task history (subtask description, its own prior outputs)
  - 50% for the shared WorldState (what all other models have produced this session)

The WorldState is a structured document updated after each parallel round.
It's the single source of truth all models read at the start of every round —
like a shared scratchpad that survives across rounds.

Token counting:
  We use a character-based approximation (4 chars ≈ 1 token), which is
  accurate enough for budget enforcement without adding tiktoken as a dependency.

Context windows are fetched live from the OpenRouter API via the model
registry — no hardcoded values. Falls back to 100K if a model is unknown.
"""

from dataclasses import dataclass, field
from typing import Dict, List, Optional

# Characters per token approximation
CHARS_PER_TOKEN = 4

# Fallback when a model isn't in the OpenRouter catalog
DEFAULT_CONTEXT_WINDOW = 100_000

# 50/50 split
OWN_TASK_FRACTION  = 0.50
WORLD_STATE_FRACTION = 0.50


def _token_estimate(text: str) -> int:
    return max(1, len(text) // CHARS_PER_TOKEN)


def _truncate_to_tokens(text: str, max_tokens: int, from_end: bool = True) -> str:
    """Truncate text to fit within max_tokens, keeping the most recent content."""
    max_chars = max_tokens * CHARS_PER_TOKEN
    if len(text) <= max_chars:
        return text
    if from_end:
        return "...[truncated for context budget]\n" + text[-max_chars:]
    return text[:max_chars] + "\n...[truncated for context budget]"


# ─── WorldState ───────────────────────────────────────────────────────────────

@dataclass
class SubtaskEntry:
    subtask_id: str
    assigned_model: str
    description: str
    status: str = "pending"          # pending | in_progress | complete | failed
    output: str = ""
    round_completed: int = 0


@dataclass
class WorldState:
    """
    The shared context document visible to all models.

    Serialises to a structured markdown string that every model receives
    as the "shared half" of its context budget.
    """
    objective: str = ""
    overall_plan: str = ""
    round: int = 0
    subtasks: List[SubtaskEntry] = field(default_factory=list)
    synthesis_notes: str = ""

    def update_subtask(self, subtask_id: str, output: str, status: str = "complete"):
        for st in self.subtasks:
            if st.subtask_id == subtask_id:
                st.output = output
                st.status = status
                st.round_completed = self.round
                return

    def render(self, exclude_subtask_id: Optional[str] = None) -> str:
        """
        Render the WorldState as markdown.

        exclude_subtask_id: omit a model's own subtask output from the shared
        half (it lives in the own-task half instead).
        """
        lines = [
            "# Übermensch WorldState",
            f"**Round:** {self.round}",
            f"**Objective:** {self.objective}",
            "",
            "## Plan",
            self.overall_plan or "_Router plan pending_",
            "",
            "## Subtask Progress",
        ]

        for st in self.subtasks:
            if st.subtask_id == exclude_subtask_id:
                # Only show status, not output — output is in own-task half
                lines.append(
                    f"### [{st.subtask_id}] — {st.assigned_model} [YOUR TASK — see below]"
                )
                lines.append(f"- Status: {st.status}")
            else:
                lines.append(
                    f"### [{st.subtask_id}] — {st.assigned_model} [{st.status.upper()}]"
                )
                lines.append(f"- Description: {st.description}")
                if st.output:
                    lines.append(f"- Output:\n```\n{st.output}\n```")
            lines.append("")

        if self.synthesis_notes:
            lines.append("## Notes")
            lines.append(self.synthesis_notes)

        return "\n".join(lines)

    def token_estimate(self, exclude_subtask_id: Optional[str] = None) -> int:
        return _token_estimate(self.render(exclude_subtask_id))


# ─── ContextManager ───────────────────────────────────────────────────────────

class ContextManager:
    """
    Assembles per-model message lists respecting the 50/50 token budget.

    Usage:
        cm = ContextManager(world_state)
        messages = cm.build_messages(
            model_id="anthropic/claude-sonnet-4-20250514",
            subtask_id="subtask_001",
            own_task_messages=[...],  # this model's conversation so far
        )
        # pass messages directly to OpenRouterAdapter.call(..., messages=messages)
    """

    def __init__(self, world_state: WorldState, context_windows: Dict[str, int] = None):
        self.world_state = world_state
        self._context_windows = context_windows or {}

    def context_window(self, model_id: str) -> int:
        """Return usable context window for a given model ID (from OpenRouter data)."""
        if model_id in self._context_windows:
            return self._context_windows[model_id]
        # Fuzzy match — strip :free, :beta suffixes
        base = model_id.split(":")[0]
        for known, size in self._context_windows.items():
            if known.split(":")[0] == base:
                return size
        return DEFAULT_CONTEXT_WINDOW

    def budgets(self, model_id: str) -> Dict[str, int]:
        """Return token budgets for each context half."""
        total = self.context_window(model_id)
        return {
            "own_task":    int(total * OWN_TASK_FRACTION),
            "world_state": int(total * WORLD_STATE_FRACTION),
            "total":       total,
        }

    def build_messages(
        self,
        model_id: str,
        subtask_id: str,
        subtask_description: str,
        own_history: Optional[List[dict]] = None,
        user_prompt: str = "",
        system_prompt: Optional[str] = None,
    ) -> List[dict]:
        """
        Build the messages list for a single model call with budget enforcement.

        Layout:
          [system]          ← system prompt (not counted against budget)
          [user: world]     ← shared WorldState (≤ 50% budget)
          [user: task]      ← own subtask + history (≤ 50% budget)
        """
        budget = self.budgets(model_id)
        messages = []

        # ── System prompt ──
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})

        # ── Shared WorldState half (50%) ──
        world_text = self.world_state.render(exclude_subtask_id=subtask_id)
        world_text = _truncate_to_tokens(world_text, budget["world_state"])
        messages.append({
            "role": "user",
            "content": (
                "## Shared WorldState\n"
                "This is the current shared context. All models can see this. "
                "Read it to understand what others have done before proceeding.\n\n"
                f"{world_text}"
            ),
        })
        messages.append({
            "role": "assistant",
            "content": "Understood. I have read the WorldState.",
        })

        # ── Own task half (50%) ──
        own_budget = budget["own_task"]

        own_lines = [
            "## Your Assigned Subtask",
            f"**ID:** {subtask_id}",
            f"**Task:** {subtask_description}",
        ]
        if user_prompt:
            own_lines += ["", f"**Original user query:** {user_prompt}"]

        # Include prior own outputs from history (most recent first, budget permitting)
        if own_history:
            own_lines += ["", "## Your Prior Work This Session"]
            history_budget = max(0, own_budget - _token_estimate("\n".join(own_lines)))
            # Walk history in reverse, add while budget allows
            kept = []
            for msg in reversed(own_history):
                entry = f"[{msg['role'].upper()}]: {msg.get('content', '')}"
                if _token_estimate(entry) < history_budget:
                    kept.append(entry)
                    history_budget -= _token_estimate(entry)
                else:
                    break
            if kept:
                own_lines.append("\n".join(reversed(kept)))

        own_lines += ["", "Now complete your task. Be precise and self-contained:"]
        own_text = "\n".join(own_lines)
        own_text = _truncate_to_tokens(own_text, own_budget)

        messages.append({"role": "user", "content": own_text})

        return messages

    def token_usage_report(self, model_id: str, subtask_id: str) -> Dict[str, int]:
        """Diagnostic — show how much of the budget each half is using."""
        budget = self.budgets(model_id)
        world_tokens = self.world_state.token_estimate(exclude_subtask_id=subtask_id)
        return {
            "model": model_id,
            "context_window": budget["total"],
            "world_state_used": world_tokens,
            "world_state_budget": budget["world_state"],
            "world_state_pct": round(world_tokens / budget["world_state"] * 100, 1),
            "own_task_budget": budget["own_task"],
        }
