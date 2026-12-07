"""Ringkasan riwayat yang tetap disimpan setelah isi dihapus (masa simpan habis)."""

from app.services.auth import _source_filename, history_summary


def test_plagiarism_uses_similarity_index():
    s = history_summary({"integrity_index": 36.4, "overall_similarity": 36.4, "sources": []})
    assert s == {"score": 36.4, "score_label": "Kemiripan"}


def test_ai_detector_probability():
    assert history_summary({"ai_probability": 81})["score_label"] == "Terdeteksi AI"


def test_grader_and_grammar():
    assert history_summary({"overall_score": 77, "grade": "B"})["score"] == 77.0
    assert history_summary({"score": 92, "corrected": "x"})["score_label"] == "Skor"


def test_no_score_or_invalid_values():
    assert history_summary({"result": "teks"}) == {}
    assert history_summary({"ai_probability": None, "score": True}) == {}
    assert history_summary({"score": 250}) == {}
    assert history_summary(None) == {}


def test_source_filename():
    assert _source_filename({"source_filename": " skripsi.docx "}) == "skripsi.docx"
    assert _source_filename({"source_filename": ""}) is None
    assert _source_filename([]) is None
