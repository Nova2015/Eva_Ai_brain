from eva_dataset_agent.src import quality_analyzer


def _write_jsonl(path, texts):
    import json
    path.write_text("".join(json.dumps({"text": value}) + "\n" for value in texts), encoding="utf-8")


def test_repeated_records_within_one_file_are_not_cross_file_duplicates(tmp_path, monkeypatch):
    incoming = tmp_path / "incoming"
    incoming.mkdir()
    source = incoming / "train.jsonl"
    _write_jsonl(source, ["a sufficiently long sample record", "a sufficiently long sample record"])
    monkeypatch.setattr(quality_analyzer, "INCOMING", incoming)

    stats = quality_analyzer.inspect_file(source, {}, {})

    assert stats["duplicate_records"] == 1
    assert stats["cross_file_duplicates"] == 0
    assert stats["cross_file_duplicate_sources"] == {}


def test_same_record_in_distinct_files_tracks_source_provenance(tmp_path, monkeypatch):
    incoming = tmp_path / "incoming"
    incoming.mkdir()
    first = incoming / "train.jsonl"
    second = incoming / "validation.jsonl"
    _write_jsonl(first, ["a sufficiently long shared sample"])
    _write_jsonl(second, ["a sufficiently long shared sample"])
    monkeypatch.setattr(quality_analyzer, "INCOMING", incoming)

    hashes = {}
    first_stats = quality_analyzer.inspect_file(first, hashes, {})
    second_stats = quality_analyzer.inspect_file(second, hashes, {})

    assert first_stats["cross_file_duplicates"] == 0
    assert second_stats["cross_file_duplicates"] == 1
    assert second_stats["cross_file_duplicate_sources"] == {"train.jsonl": 1}


def test_cross_file_duplicate_occurrences_track_multiple_source_files(tmp_path, monkeypatch):
    incoming = tmp_path / "incoming"
    incoming.mkdir()
    paths = [incoming / name for name in ("train.jsonl", "validation.jsonl", "test.jsonl")]
    for path in paths:
        _write_jsonl(path, ["shared record long enough", "shared record long enough"])
    monkeypatch.setattr(quality_analyzer, "INCOMING", incoming)

    hashes = {}
    results = [quality_analyzer.inspect_file(path, hashes, {}) for path in paths]

    assert [item["cross_file_duplicates"] for item in results] == [0, 2, 2]
    assert results[1]["cross_file_duplicate_sources"] == {"train.jsonl": 2}
    assert results[2]["cross_file_duplicate_sources"] == {"train.jsonl": 2, "validation.jsonl": 2}
