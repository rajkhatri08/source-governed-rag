import hashlib
from functools import cached_property
from pathlib import Path

import chromadb
import numpy as np
import onnxruntime
from chromadb.errors import NotFoundError
from chromadb.utils.embedding_functions import ONNXMiniLM_L6_V2

# Where the model's files live: inside the project (gitignored), not in Chroma's default ~/.cache/chroma. On Render
# only the project folder carries over from the build to the running service, so the model downloaded during the build
# (Render's Build Command embeds one text) is loaded from disk at every start, instead of 79 MB fetched from S3
# each time. Chroma downloads into it only if its files are missing, and checks the archive's SHA-256, so the
# model, and every vector it computes, is the same as before.
MODEL_FOLDER = Path(__file__).resolve().parent / "onnx_models" / ONNXMiniLM_L6_V2.MODEL_NAME


class OneThreadMiniLM(ONNXMiniLM_L6_V2):
    """Chroma's default model, all-MiniLM-L6-v2 with ONNX, run on one thread by ONNX Runtime's CPU provider.

    Only the session differs from Chroma's own. On Render the service may use 15 ms of CPU in every 100 ms of a machine
    with 8 CPUs, and ONNX Runtime's own choice of threads spent about 75% more CPU on the same text than one thread
    (measured on the 48 evaluation questions, padded), for vectors that are bit-identical. Chroma also passes Azure's
    provider, which runs none of this model's work: without it, the vectors are bit-identical too.
    """

    DOWNLOAD_PATH = MODEL_FOLDER

    @cached_property
    def model(self) -> onnxruntime.InferenceSession:
        options = onnxruntime.SessionOptions()
        options.log_severity_level = 3  # as Chroma's: ONNX Runtime's warnings stay out of the log
        options.graph_optimization_level = onnxruntime.GraphOptimizationLevel.ORT_ENABLE_ALL  # as Chroma's
        options.intra_op_num_threads = 1
        options.inter_op_num_threads = 1
        return onnxruntime.InferenceSession(str(Path(self.DOWNLOAD_PATH) / self.EXTRACTED_FOLDER_NAME / "model.onnx"),
                                            sess_options=options, providers=["CPUExecutionProvider"])


# The one embedding model in this process, used for everything: embed_question() embeds every question with it, and
# embed() computes the vectors that uploads store. Kept as one instance: Chroma's DefaultEmbeddingFunction makes a new
# one, loading the model again (~170 MB), on every call. api.py's startup loads it once.
EMBEDDER = OneThreadMiniLM()
# Stored with each vector. Change it whenever the embedding function changes (requirements.txt pins chromadb and
# onnxruntime): startup then ignores the old vectors and embeds again, rather than mix two models' numbers. Running on
# one thread (Ship 2.2) didn't change it: the vectors are bit-identical.
EMBEDDING_MODEL = "chromadb default: all-MiniLM-L6-v2 (ONNX)"
# The index measures L2 distance, as it did with Chroma's default embedder, so every distance and the 1.2
# cutoff mean what they did. It must be pinned: given this model, Chroma would otherwise choose cosine.
DISTANCE = "l2"
# Texts per model call when embedding chunks. The model pads every text to 256 tokens, so a call's working
# memory grows with how many texts it holds, and stays reserved afterwards; the vectors are the same either
# way. Measured on 300 chunks (P0.3b): one text per call needed no memory beyond the loaded model and the
# least CPU; 32 per call (the embedder's default) peaked about 230 MB higher.
EMBED_BATCH = 1


def content_hash(text: str) -> str:
    """The SHA-256 of a text, as 64 hex characters. It changes whenever the text does."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def make_chunk_id(filename: str, index: int, text: str) -> str:
    """A chunk's id, from what the chunk is rather than when it was loaded: the same chunk gets the same id on every start."""
    return f"{filename}::{index}::{content_hash(text)[:12]}"


def new_index(name: str = "gdpr"):
    """A new, empty collection that embeds with EMBEDDER and measures L2 distance.

    One left from earlier in this process under the same name (an uvicorn reload) is dropped first: every in-memory
    client in a process shares its collections. A measurement that needs two indexes at once gives the second its own
    name (evals/run_ab.py, from P3.2); the app has one, under the default.
    """
    client = chromadb.Client()
    try:
        client.delete_collection(name)
    except NotFoundError:
        pass
    return client.create_collection(name, embedding_function=EMBEDDER, configuration={"hnsw": {"space": DISTANCE}})


def search(collection, question, n):
    """The n chunks nearest the question, as four lists: their texts, ids, distances and metadata.

    The question is embedded by embed_question(), with the model the index was built with, then the index is searched
    by that vector.
    """
    return search_by_vector(collection, embed_question(question), n)


def search_by_vector(collection, vector: list[float], n: int) -> tuple[list, list, list, list]:
    """The n chunks nearest a vector, as search() returns them."""
    results = collection.query(query_embeddings=[vector], n_results=n)
    return results["documents"][0], results["ids"][0], results["distances"][0], results["metadatas"][0]


def embed(texts: list[str]) -> list[list[float]]:
    """Each text's vector, as plain floats: a chunk's, to store and index. Chroma's own call, padded to 256 tokens.

    EMBED_BATCH texts per call to the model, so the memory needed doesn't grow with the number of texts.
    """
    vectors = []
    for start in range(0, len(texts), EMBED_BATCH):
        vectors.extend(vector.tolist() for vector in EMBEDDER(texts[start:start + EMBED_BATCH]))
    return vectors


def embed_question(question: str) -> list[float]:
    """A question's vector, as plain floats, from the same model as embed(), but at the question's own length.

    The model's tokenizer pads every text to 256 tokens, so a 12-token question cost as much as a full chunk. Here
    only the question's own tokens reach the model. The padding was masked out of the result anyway, so the vector is
    the padded one to within 1e-7. On the 48 evaluation questions, the same chunks come back, in the same order.
    """
    EMBEDDER._download_model_if_not_exists()  # as Chroma's own call does first: fetched only if the files are missing
    encoding = EMBEDDER.tokenizer.encode(question)  # Chroma's tokenizer: truncated to 256 tokens, then padded to 256
    length = sum(encoding.attention_mask)  # the question's own tokens; the rest is padding
    ids = np.array([encoding.ids[:length]], dtype=np.int64)
    mask = np.array([encoding.attention_mask[:length]], dtype=np.int64)
    hidden = EMBEDDER.model.run(None, {"input_ids": ids, "attention_mask": mask, "token_type_ids": np.zeros_like(ids)})[0]
    # The mean of its tokens' vectors, then scaled to length 1, as Chroma's own call does it (in float64, then float32)
    expanded = np.broadcast_to(np.expand_dims(mask, -1), hidden.shape)
    pooled = np.sum(hidden * expanded, 1) / np.clip(expanded.sum(1), a_min=1e-9, a_max=None)
    return (pooled / np.linalg.norm(pooled, axis=1, keepdims=True)).astype(np.float32)[0].tolist()


def onnx_settings(session) -> str:
    """How ONNX Runtime runs the embedding model, for the startup log: its version, its threads and its providers.

    `session` is the model's ONNX Runtime session. A thread count of 0 means ONNX Runtime chooses one itself.
    """
    options = session.get_session_options()
    return (f"ONNX Runtime {onnxruntime.__version__}: intra-op threads {options.intra_op_num_threads}, "
            f"inter-op threads {options.inter_op_num_threads} (0: its own choice), "
            f"providers {', '.join(session.get_providers())}")


def add_to_index(collection, ids, chunks, metadatas, embeddings=None):
    """Add chunks to the index with their vectors. Given no vectors, Chroma computes them, which is the slow part."""
    collection.add(ids=ids, documents=chunks, metadatas=metadatas, embeddings=embeddings)
    return len(chunks)


def remove_from_index(collection, filename: str) -> int:
    """Delete every chunk of one document from the index; returns how many there were (0 is not an error)."""
    return collection.delete(where={"source": filename})["deleted"]
