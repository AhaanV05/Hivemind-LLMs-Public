# fusion/fusion.py
from typing import List

def simple_fuse(partials: List[str], provenance: List[dict]):
    """
    Naive fusion: join partials preserving order and add provenance summary.
    Replace later with weighted merging + verification.
    """
    joined = "\n\n".join(partials)
    pm_lines = []
    for p in provenance:
        task_id = p.get('subtask_id') or p.get('chunk_id', '?')
        model = p.get('model', '?')
        reason = p.get('reason', '')
        conf = p.get('confidence')
        line = f"{task_id} -> {model} (conf={conf})"
        if reason:
            line += f" [{reason}]"
        pm_lines.append(line)
    pm = "\n\nPROVENANCE:\n" + "\n".join(pm_lines)
    return joined + pm

async def final_polish(adapter, text: str):
    """
    Optional: call adapter to polish/format text. Provided for clarity.
    """
    return await adapter.call(f"Polish:\n\n{text}")
