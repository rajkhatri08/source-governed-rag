from pathlib import Path
from types import SimpleNamespace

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


def test_a_search_embeds_the_question_with_the_shared_model_then_searches_by_its_vector(monkeypatch):
    collection = retrieve.new_index()  # made before the model is replaced: Chroma checks the model it is given
    retrieve.add_to_index(collection, ["a.txt::0::x", "b.txt::0::y"], ["near", "far"],
                          [{"source": "a.txt"}, {"source": "b.txt"}], [[0.5, 0.25], [3.0, 4.0]])
    asked = []

    def model(texts):
        asked.append(texts)
        return [Vector([0.5, 0.25]) for _ in texts]

    monkeypatch.setattr(retrieve, "EMBEDDER", model)
    texts, ids, distances, metas = retrieve.search(collection, "how fast must a breach be reported", 2)
    assert asked == [["how fast must a breach be reported"]]
    assert (texts, ids, metas) == (["near", "far"], ["a.txt::0::x", "b.txt::0::y"],
                                   [{"source": "a.txt"}, {"source": "b.txt"}])
    assert distances[0] == 0.0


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
