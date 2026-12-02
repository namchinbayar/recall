from recall import db, embed
from recall.config import Settings


class Chunks:
    def __init__(self, docs):
        self.docs, self.written = docs, []

    def find(self, query, fields):
        return [d for d in self.docs if d["model"] != query["model"]["$ne"] and "vault" not in d["tags"]]

    def bulk_write(self, ops, ordered):
        self.written.extend(ops)


def test_what_is_stored_can_use_a_larger_model_than_the_questions():
    assert Settings(mongodb_uri="m", voyage_api_key="k").doc_model == "voyage-4"
    assert Settings(mongodb_uri="m", voyage_api_key="k", document_model="voyage-4-large").doc_model == "voyage-4-large"


def test_reembed_does_the_chunks_of_another_model_in_bounded_requests_and_leaves_the_vault(monkeypatch):
    docs = [{"_id": i, "text": "x" * 60_000, "model": "voyage-4", "tags": []} for i in range(5)]
    docs += [{"_id": 5, "text": "done", "model": "voyage-4-large", "tags": []},
             {"_id": 6, "text": "passport", "model": "voyage-4", "tags": ["vault"]},
             {"_id": 7, "text": "  ", "model": "voyage-4", "tags": []}]
    chunks, requests = Chunks(docs), []
    monkeypatch.setattr(db, "chunks", lambda settings: chunks)
    monkeypatch.setattr(embed, "embed_documents", lambda settings, texts: requests.append(len(texts)) or [[0.5]] * len(texts))
    settings = Settings(mongodb_uri="m", voyage_api_key="k", document_model="voyage-4-large")
    seen = []
    assert embed.reembed(settings, progress=seen.append) == (5, 300_000)
    assert requests == [2, 2, 1] and seen == [2, 2, 1]             # 150,000 characters a request at most
    assert [op._filter["_id"] for op in chunks.written] == [0, 1, 2, 3, 4]
    assert chunks.written[0]._doc == {"$set": {"embedding": [0.5], "model": "voyage-4-large"}}
