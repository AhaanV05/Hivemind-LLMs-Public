# chunker/intent_chunker.py
import os
from sentence_transformers import SentenceTransformer, util
import numpy as np
import uuid
import re

MODEL_NAME = os.environ.get("SENTENCE_MODEL", "all-MiniLM-L6-v2")
EMBED_MODEL = SentenceTransformer(MODEL_NAME)

# Domain anchors - tweak these representative strings per domain
DOMAIN_ANCHORS = {
    "coding": ["write code", "implement", "function", "python", "java", "unit test"],
    "nlp": ["summarize", "paraphrase", "translate", "explain in simple terms"],
    "reasoning": ["prove", "show that", "why", "theorem", "reasoning", "logic"],
    "math": ["calculate", "integral", "matrix", "probability"],
    "image": ["generate image", "photo", "render", "image"],
    "other": ["general", "advice", "strategy"]
}

# Precompute anchor embeddings
ANCHOR_EMB = {d: EMBED_MODEL.encode(" ".join(phrases), convert_to_tensor=True) for d, phrases in DOMAIN_ANCHORS.items()}


def intent_scores(text: str):
    emb = EMBED_MODEL.encode(text, convert_to_tensor=True)
    scores = {}
    for d, aemb in ANCHOR_EMB.items():
        scores[d] = float(util.cos_sim(emb, aemb).item())
    # clip negatives and normalize to sum 1
    arr = np.array([max(0.0, s) for s in scores.values()])
    if arr.sum() == 0:
        # fallback uniform
        n = len(arr)
        probs = np.ones(n) / n
    else:
        probs = arr / arr.sum()
    return dict(zip(list(ANCHOR_EMB.keys()), [round(float(p), 4) for p in probs]))


def chunk_text(text: str, target_chunks: int = 100):
    # naive sentence split then group to target_chunks
    sents = re.split(r'(?<=[.!?])\s+', text.strip())
    if len(sents) == 0:
        sents = [text]
    if len(sents) >= target_chunks:
        # group into approx target_chunks groups by coarse chunking
        step = max(1, len(sents) // target_chunks)
        groups = [' '.join(sents[i:i+step]) for i in range(0, len(sents), step)]
    else:
        groups = sents

    chunks = []
    for i, g in enumerate(groups):
        scores = intent_scores(g)
        chunks.append({
            "id": f"chunk_{i:03d}",
            "text": g,
            "domain_scores": scores,
            "priority": 1.0 / len(groups)
        })
    # If fewer than target_chunks, we can duplicate or keep as is; keep as is for now
    return chunks
