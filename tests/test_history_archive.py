"""Lossless history-format tests including the actual checked-in legacy archive."""
import json
from pathlib import Path

import pytest

from scripts import source_trust as trust


def test_checked_in_archive_can_be_written_and_reloaded_without_loss(tmp_path):
    index = Path(__file__).resolve().parents[1] / "docs" / "data" / trust.HISTORY_INDEX
    original = trust.read_history(index)
    paths = trust.write_history(tmp_path, original)
    reloaded = trust.read_history(tmp_path / trust.HISTORY_INDEX)
    assert original["rows"]
    assert len(reloaded["rows"]) == len(original["rows"])
    assert reloaded == original
    trust.validate_publish_file_sizes(tmp_path)
    print(f"History round trip: {len(reloaded['rows'])} rows; "
          f"{index.stat().st_size} index bytes before; {len(paths)} files / "
          f"{sum((tmp_path / p).stat().st_size for p in paths)} bytes after")


def sample():
    return {"schema_version": 1, "date_basis": "UTC", "limitations": "test",
            "rows": [{"symbol": "Æ.OL", "date": f"2026-12-{day:02}",
                      "payload": {"note": "på Oslo Børs" * 24, "x": None, "y": [0, 1.5]}}
                     for day in range(1, 11)]}


def test_compact_v1_archive_contract_unchanged(tmp_path):
    original = sample()
    paths = trust.write_history(tmp_path, original)
    assert paths == [trust.HISTORY_INDEX]
    assert json.loads((tmp_path / trust.HISTORY_INDEX).read_bytes()) == original


@pytest.mark.parametrize("failure", [None, "missing", "corrupt", "wrong_count", "bad_path"])
def test_sharded_history_round_trip_and_integrity(tmp_path, failure):
    original = sample()
    paths = trust.write_history(tmp_path, original, max_bytes=2048)
    assert len(paths) >= 3
    assert max((tmp_path / p).stat().st_size for p in paths) <= 2048
    path = tmp_path / trust.HISTORY_INDEX
    index = trust.read_json(path)
    assert index["schema_version"] == 2
    shard = tmp_path / paths[1]
    if failure == "missing":
        shard.unlink()
    elif failure == "corrupt":
        shard.write_bytes(shard.read_bytes() + b" ")
    elif failure == "wrong_count":
        index["observation_count"] += 1
        trust.write_json(path, index)
    elif failure == "bad_path":
        index["shards"][0]["path"] = "../history.json"
        trust.write_json(path, index)
    if failure:
        with pytest.raises((OSError, ValueError)):
            trust.read_history(path)
    else:
        assert trust.read_history(path) == original


def test_cannot_publish_blob_over_budget(tmp_path, monkeypatch):
    monkeypatch.setattr(trust, "HISTORY_MAX_BYTES", 16)
    (tmp_path / "other.json").write_bytes(b"0" * 17)
    with pytest.raises(ValueError, match="other.json"):
        trust.validate_publish_file_sizes(tmp_path)


def test_cannot_split_single_oversized_observation(tmp_path):
    with pytest.raises(ValueError, match="One daily history observation"):
        trust.write_history(tmp_path, sample(), max_bytes=180)
