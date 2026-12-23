import tempfile
import unittest
from pathlib import Path

from newscatcher.fixaword_store import add_entry, get_entry, is_valid_entry_id, list_entries, remove_entry
from newscatcher.workarounds_store import add_workaround, load_workarounds


def _audio(tmp_path: Path, name: str, data: bytes = b"ID3") -> Path:
    p = tmp_path / name
    p.write_bytes(data)
    return p


class FixAWordStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp_path = Path(self._tmp.name)

    def test_add_list_get_remove(self) -> None:
        base = self.tmp_path / "FixAWord"
        a1 = _audio(self.tmp_path, "a.mp3")
        entry, created = add_entry(base, 1, "https://example.com/x", "Hello World", "body", [a1])
        assert created
        assert is_valid_entry_id(entry.id)
        assert entry.read_text() == "body"
        assert [p.name for p in entry.audio_paths] == ["audio_01.mp3"]

        assert [e.id for e in list_entries(base, 1)] == [entry.id]
        assert list_entries(base, 2) == []
        assert get_entry(base, 2, entry.id) is None
        assert get_entry(base, 1, "../etc") is None

        got = get_entry(base, 1, entry.id)
        assert got is not None and got.title == "Hello World"

        assert remove_entry(base, 1, entry.id)
        assert list_entries(base, 1) == []
        assert not remove_entry(base, 1, entry.id)

    def test_same_url_replaces_entry(self) -> None:
        base = self.tmp_path / "FixAWord"
        first, _ = add_entry(
            base, 1, "https://example.com/x", "T", "old", [_audio(self.tmp_path, "a.mp3"), _audio(self.tmp_path, "b.mp3")]
        )
        second, created = add_entry(base, 1, "https://example.com/x", "T", "new", [_audio(self.tmp_path, "c.mp3")])
        assert not created
        assert second.id == first.id
        assert len(list_entries(base, 1)) == 1
        assert second.read_text() == "new"
        assert [p.name for p in second.audio_paths] == ["audio_01.mp3"]

    def test_missing_audio_saves_article_only(self) -> None:
        entry, _ = add_entry(self.tmp_path / "F", 1, "u", "T", "body", [self.tmp_path / "gone.mp3"])
        assert entry.audio_paths == []
        assert entry.read_text() == "body"

    def test_workarounds(self) -> None:
        path = self.tmp_path / "data" / "w.json"
        assert add_workaround(path, "Example.com", "https://example.com/a")
        assert not add_workaround(path, "example.com", "https://example.com/b")
        assert not add_workaround(path, "example.com", "https://example.com/b")
        sites = load_workarounds(path)
        assert len(sites) == 1
        assert sites[0]["urls"] == ["https://example.com/a", "https://example.com/b"]



if __name__ == "__main__":
    unittest.main()
