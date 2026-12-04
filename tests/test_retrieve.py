from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

import retrieve


class Vector(list):
    """Stands in for the numpy array the model returns for one text."""

    def tolist(self) -> list:
        return list(self)


def test_embed_sends_the_model_at_most_embed_batch_texts_per_call_and_keeps_their_order(monkeypatch):
    calls = []

    def model(texts):
        calls.append(len(texts))
        return [Vector([float(len(text))]) for text in texts]

    monkeypatch.setattr(retrieve, "EMBEDDER", model)
    monkeypatch.setattr(retrieve, "EMBED_BATCH", 2)
    assert retrieve.embed(["a", "bb", "ccc", "dddd", "eeeee"]) == [[1.0], [2.0], [3.0], [4.0], [5.0]]
    assert calls == [2, 2, 1]


def test_the_model_lives_inside_the_project_so_the_build_can_ship_it():
    """On Render only the project folder carries over from the build; anywhere else, every start downloads it."""
    project = Path(retrieve.__file__).resolve().parent
    assert Path(retrieve.EMBEDDER.DOWNLOAD_PATH).is_relative_to(project)


def test_a_search_embeds_the_question_then_searches_the_index_by_its_vector(monkeypatch):
    collection = retrieve.new_index()
    retrieve.add_to_index(collection, ["a.txt::0::x", "b.txt::0::y"], ["near", "far"],
                          [{"source": "a.txt"}, {"source": "b.txt"}], [[0.5, 0.25], [3.0, 4.0]])
    asked = []

    def embed_question(question: str) -> list[float]:
        asked.append(question)
        return [0.5, 0.25]

    monkeypatch.setattr(retrieve, "embed_question", embed_question)
    texts, ids, distances, metas = retrieve.search(collection, "how fast must a breach be reported", 2)
    assert asked == ["how fast must a breach be reported"]
    assert (texts, ids, metas) == (["near", "far"], ["a.txt::0::x", "b.txt::0::y"],
                                   [{"source": "a.txt"}, {"source": "b.txt"}])
    assert distances[0] == 0.0


class Encoding:
    """What the model's tokenizer gives for a text: its token ids and attention mask, padded (here to 8, not 256)."""

    def __init__(self, ids: list[int], attention_mask: list[int]):
        self.ids = ids
        self.attention_mask = attention_mask


class RecordingSession:
    """Stands in for the model's ONNX Runtime session: it keeps each input it is given, and answers with one fixed
    vector per token."""

    def __init__(self, token_vectors: list[list[float]]):
        self.token_vectors = token_vectors
        self.inputs = []

    def run(self, output_names, inputs: dict) -> list:
        self.inputs.append(inputs)
        tokens = inputs["input_ids"].shape[1]
        return [np.array([self.token_vectors[:tokens]], dtype=np.float32)]


def test_a_question_is_embedded_at_its_own_length_not_padded_to_256(monkeypatch):
    # Three real tokens, then padding. If the padding reached the model, its two [9, 9] vectors would pull the mean.
    session = RecordingSession([[3.0, 0.0], [1.0, 2.0], [2.0, 4.0], [9.0, 9.0], [9.0, 9.0]])
    downloads = []
    model = SimpleNamespace(
        tokenizer=SimpleNamespace(encode=lambda text: Encoding([101, 2129, 102, 0, 0, 0, 0, 0], [1, 1, 1, 0, 0, 0, 0, 0])),
        model=session,
        _download_model_if_not_exists=lambda: downloads.append(True),
    )
    monkeypatch.setattr(retrieve, "EMBEDDER", model)
    vector = retrieve.embed_question("how fast")

    [inputs] = session.inputs
    assert inputs["input_ids"].tolist() == [[101, 2129, 102]]  # only the question's own tokens
    assert inputs["attention_mask"].tolist() == [[1, 1, 1]]
    assert inputs["token_type_ids"].tolist() == [[0, 0, 0]]
    assert all(array.dtype == np.int64 for array in inputs.values())
    assert downloads == [True]  # as Chroma's own call does first: the files are fetched if they are missing
    # The mean of the three tokens' vectors is [2, 2], and at length 1, [0.7071…, 0.7071…]
    assert vector == pytest.approx([2 ** -0.5, 2 ** -0.5])
    assert all(isinstance(value, float) for value in vector)


def test_the_model_runs_on_one_thread_with_only_the_cpu_provider(monkeypatch):
    made = []

    class InferenceSession:
        def __init__(self, path: str, sess_options, providers: list[str]):
            made.append((path, sess_options, providers))

    monkeypatch.setattr(retrieve.onnxruntime, "InferenceSession", InferenceSession)
    retrieve.OneThreadMiniLM().model  # building the session is all this test needs

    [(path, options, providers)] = made
    assert path == str(retrieve.MODEL_FOLDER / "onnx" / "model.onnx")
    assert providers == ["CPUExecutionProvider"]
    assert (options.intra_op_num_threads, options.inter_op_num_threads) == (1, 1)
    # Chroma's own settings, so the model's arithmetic is as before
    assert options.graph_optimization_level == retrieve.onnxruntime.GraphOptimizationLevel.ORT_ENABLE_ALL
    assert options.log_severity_level == 3


class Session:
    """Stands in for the model's ONNX Runtime session, with ONNX Runtime's defaults."""

    def get_session_options(self):
        return SimpleNamespace(intra_op_num_threads=0, inter_op_num_threads=0)

    def get_providers(self) -> list[str]:
        return ["CPUExecutionProvider"]


def test_the_startup_onnx_line_names_the_runtime_its_threads_and_its_providers():
    line = retrieve.onnx_settings(Session())
    assert line.startswith("ONNX Runtime ")
    assert line.endswith(": intra-op threads 0, inter-op threads 0 (0: its own choice), providers CPUExecutionProvider")


def test_the_index_measures_l2_distance_with_the_shared_model():
    collection = retrieve.new_index()  # an empty in-memory collection: nothing is embedded or downloaded
    assert collection.configuration["hnsw"]["space"] == "l2"
    assert collection._embedding_function is retrieve.EMBEDDER


def test_two_indexes_with_their_own_names_live_side_by_side_and_a_new_one_replaces_its_namesake():
    """From P3.2: evals/run_ab.py holds the 48's index and the injection group's at once."""
    first = retrieve.new_index()
    retrieve.add_to_index(first, ["a.txt::0::x"], ["one"], [{"source": "a.txt"}], [[0.5]])
    second = retrieve.new_index("gdpr-injection")
    retrieve.add_to_index(second, ["b.txt::0::y"], ["two"], [{"source": "b.txt"}], [[0.25]])
    assert (first.get()["ids"], second.get()["ids"]) == (["a.txt::0::x"], ["b.txt::0::y"])
    assert retrieve.new_index("gdpr-injection").count() == 0  # the same name again: a new, empty index


def test_removing_a_document_from_the_index_removes_only_its_chunks_and_counts_them():
    collection = retrieve.new_index()
    retrieve.add_to_index(collection, ["a.txt::0::x", "a.txt::1::y", "b.txt::0::z"], ["one", "two", "three"],
                          [{"source": "a.txt"}, {"source": "a.txt"}, {"source": "b.txt"}], [[0.5], [0.25], [1.0]])
    assert retrieve.remove_from_index(collection, "a.txt") == 2
    assert collection.get()["ids"] == ["b.txt::0::z"]
    assert retrieve.remove_from_index(collection, "a.txt") == 0  # nothing left to remove: no error


def test_an_index_with_fewer_chunks_than_a_search_asks_for_answers_with_what_it_has():
    """Retiring documents can leave fewer than TOP_K chunks in the index, or none; a question must still be answered.

    Queried by vector, so the model isn't loaded: search() embeds the question, then queries the same way.
    """
    collection = retrieve.new_index()
    retrieve.add_to_index(collection, ["a.txt::0::x"], ["Section 1. Scope"], [{"source": "a.txt"}], [[0.5, 0.25]])
    assert collection.query(query_embeddings=[[0.5, 0.25]], n_results=5)["ids"] == [["a.txt::0::x"]]
    retrieve.remove_from_index(collection, "a.txt")
    assert collection.query(query_embeddings=[[0.5, 0.25]], n_results=5)["ids"] == [[]]
