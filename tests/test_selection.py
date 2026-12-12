class Bitset:
    def __init__(self, indexes):
        self.indexes = list(indexes)

    def get_size(self):
        return len(self.indexes)

    def get_nth(self, position):
        return self.indexes[position]


class Location:
    def __init__(self, path):
        self.path = path

    def get_path(self):
        return self.path


class FileInfo:
    def __init__(self, name, is_directory=True, path="/tmp/item"):
        self.name = name
        self.is_dir = is_directory
        self.path = path

    def get_name(self):
        return self.name

    def is_directory(self):
        return self.is_dir

    def get_location(self):
        return Location(self.path) if self.path is not None else None


class Item:
    def __init__(self, file_info):
        self.file_info = file_info

    def get_property(self, name):
        assert name == "file"
        return self.file_info


class Row:
    def __init__(self, file_info):
        self.item = Item(file_info)

    def get_item(self):
        return self.item


class Model:
    def __init__(self, bitset, rows):
        self.bitset = bitset
        self.rows = rows

    def get_selection(self):
        return self.bitset

    def get_item(self, index):
        return self.rows[index]


def test_read_selection_all_directories(fs):
    rows = [
        Row(FileInfo("A", True, "/tmp/A")),
        Row(FileInfo("B", True, "/tmp/B")),
        Row(FileInfo("A", True, "/tmp/A")),
    ]
    assert fs.read_selection(Model(Bitset([0, 1, 2]), rows)) == ("/tmp/A", "/tmp/B")


def test_read_selection_rejects_mixed_selections(fs):
    rows = [
        Row(FileInfo("A", True, "/tmp/A")),
        Row(FileInfo("note.txt", False, "/tmp/note.txt")),
    ]
    assert fs.read_selection(Model(Bitset([0, 1]), rows)) == ()


def test_read_selection_rejects_non_local_items(fs):
    rows = [Row(FileInfo("remote", True, None))]
    assert fs.read_selection(Model(Bitset([0]), rows)) == ()


def test_read_selection_empty(fs):
    assert fs.read_selection(Model(Bitset([]), [])) == ()


def test_read_selection_too_many(fs, monkeypatch):
    monkeypatch.setattr(fs, "MAX_SELECTION", 1)
    assert fs.read_selection(Model(Bitset([0, 1]), [])) == ()


def test_read_selection_without_model(fs):
    assert fs.read_selection(None) == ()


def test_read_selection_survives_broken_rows(fs):
    assert not fs.read_selection(Model(Bitset([0]), []))
