"""Voyage AI embeddings.

Questions are embedded with VOYAGE_MODEL; what is stored with VOYAGE_DOCUMENT_MODEL when that is
set (config.Settings.doc_model), and `recall reembed` moves chunks stored earlier to it."""

from __future__ import annotations

import voyageai

from .config import Settings

_client: voyageai.Client | None = None


def _vo(settings: Settings) -> voyageai.Client:
    global _client
    if _client is None:
        kwargs = {"api_key": settings.voyage_api_key}
        if settings.voyage_base_url:
            kwargs["base_url"] = settings.voyage_base_url
        _client = voyageai.Client(**kwargs)
    return _client


def embed_documents(settings: Settings, texts: list[str]) -> list[list[float]]:
    """Embed chunks for storage. Batched; Voyage caps at 128 texts per call."""
    out: list[list[float]] = []
    for i in range(0, len(texts), 128):
        batch = texts[i : i + 128]
        result = _vo(settings).embed(
            batch,
            model=settings.doc_model,
            input_type="document",
            output_dimension=settings.dimensions,
        )
        out.extend(result.embeddings)
    return out


REEMBED_TEXTS, REEMBED_CHARS = 128, 150_000     # one request: Voyage's count cap, and well under the large model's 120K tokens


def reembed(settings: Settings, dry_run: bool = False, progress=None, wait=None) -> tuple[int, int]:
    """Embed again every chunk that was stored with another model than the one set now.
    Returns (chunks done or to do, characters). A chunk's text is what was embedded, except in
    the vault, whose entries are embedded from text that is not kept in the clear: those stay."""
    import time

    from pymongo import UpdateOne

    from . import db

    coll = db.chunks(settings)
    model = settings.doc_model
    todo = {"model": {"$ne": model}, "tags": {"$ne": "vault"}, "embedding": {"$exists": True}}
    if dry_run:
        rows = list(coll.aggregate([{"$match": todo}, {"$group": {
            "_id": None, "n": {"$sum": 1}, "chars": {"$sum": {"$strLenCP": {"$ifNull": ["$text", ""]}}}}}]))
        return (rows[0]["n"], rows[0]["chars"]) if rows else (0, 0)

    def flush(batch: list[dict]) -> None:
        for attempt in range(6):
            try:
                vectors = embed_documents(settings, [d["text"] for d in batch])
                break
            except Exception as exc:                # the rate limit: wait it out, anything else is an error
                if "rate" not in str(exc).lower() or attempt == 5:
                    raise
                (wait or time.sleep)(20)
        coll.bulk_write([UpdateOne({"_id": d["_id"]}, {"$set": {"embedding": v, "model": model}})
                         for d, v in zip(batch, vectors)], ordered=False)
        if progress:
            progress(len(batch))

    done = chars = 0
    batch, size = [], 0
    for doc in list(coll.find(todo, {"text": 1})):  # the ids first: the loop changes what the query matches
        text = doc.get("text") or ""
        if not text.strip():
            continue
        if batch and (len(batch) >= REEMBED_TEXTS or size + len(text) > REEMBED_CHARS):
            flush(batch)
            batch, size = [], 0
        batch.append(doc)
        size += len(text)
        done, chars = done + 1, chars + len(text)
    if batch:
        flush(batch)
    return done, chars


def embed_query(settings: Settings, text: str) -> list[float]:
    """Embed a search query. Uses input_type='query', which matters for Voyage."""
    result = _vo(settings).embed(
        [text],
        model=settings.voyage_model,
        input_type="query",
        output_dimension=settings.dimensions,
    )
    return result.embeddings[0]


def rerank(settings: Settings, query: str, documents: list[str]) -> list[float]:
    """Relevance score per document, in input order."""
    result = _vo(settings).rerank(query, documents, model=settings.rerank_model, truncation=True)
    scores = [0.0] * len(documents)
    for r in result.results:
        scores[r.index] = r.relevance_score
    return scores
