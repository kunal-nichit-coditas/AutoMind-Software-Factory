import pytest

import files


def test_parse_two_blocks():
    text = "intro\n=== FILE: main.py ===\nprint(1)\n=== FILE: test_main.py ===\ndef test_x():\n    assert True\n"
    assert files.parse_file_blocks(text) == {
        "main.py": "print(1)\n",
        "test_main.py": "def test_x():\n    assert True\n",
    }


def test_parse_strips_code_fences():
    text = "=== FILE: main.py ===\n```python\nprint(1)\n```\n"
    assert files.parse_file_blocks(text) == {"main.py": "print(1)\n"}


def test_parse_no_blocks_returns_empty():
    assert files.parse_file_blocks("sorry, here is some prose") == {}


@pytest.mark.parametrize("bad", ["../x.py", "/etc/x.py", "C:/x.py", "a/../../x.py"])
def test_safe_path_rejects(tmp_path, bad):
    with pytest.raises(ValueError):
        files.safe_path(tmp_path, bad)


def test_write_files_refuses_unsafe_and_writes_rest(tmp_path):
    written, refused = files.write_files(tmp_path, {"main.py": "x\n", "../evil.py": "y\n"}, freeze_tests=False)
    assert written == ["main.py"] and refused == ["../evil.py"]
    assert (tmp_path / "main.py").read_text(encoding="utf-8") == "x\n"


def test_freeze_tests_refuses_existing_test_file(tmp_path):
    (tmp_path / "test_a.py").write_text("orig\n", encoding="utf-8")
    written, refused = files.write_files(
        tmp_path, {"test_a.py": "weakened\n", "test_new.py": "n\n", "main.py": "m\n"}, freeze_tests=True)
    assert refused == ["test_a.py"]
    assert sorted(written) == ["main.py", "test_new.py"]
    assert (tmp_path / "test_a.py").read_text(encoding="utf-8") == "orig\n"


def test_clear_source_files_keeps_tests(tmp_path):
    for name in ["main.py", "util/helpers.py", "test_main.py"]:
        p = tmp_path / name; p.parent.mkdir(parents=True, exist_ok=True); p.write_text("x", encoding="utf-8")
    deleted = files.clear_source_files(tmp_path)
    assert sorted(deleted) == ["main.py", "util/helpers.py"]
    assert (tmp_path / "test_main.py").exists()


def test_read_tree_roundtrips(tmp_path):
    files.write_files(tmp_path, {"main.py": "a\n", "test_main.py": "b\n"}, freeze_tests=False)
    assert files.parse_file_blocks(files.read_tree(tmp_path)) == {"main.py": "a\n", "test_main.py": "b\n"}


def test_unicode_written_as_utf8(tmp_path):
    files.write_files(tmp_path, {"main.py": "print('₹ 🎉')\n"}, freeze_tests=False)
    assert (tmp_path / "main.py").read_bytes().decode("utf-8") == "print('₹ 🎉')\n"


def test_parse_fence_around_whole_reply_leaves_no_stray_fence():
    text = "```\n=== FILE: main.py ===\nprint(1)\n=== FILE: test_main.py ===\ndef test_x():\n    assert True\n```\n"
    assert files.parse_file_blocks(text) == {
        "main.py": "print(1)\n",
        "test_main.py": "def test_x():\n    assert True\n",
    }


def test_parse_fenced_file_with_trailing_prose_keeps_only_the_code():
    text = "=== FILE: test_main.py ===\n```python\ndef test_x():\n    assert True\n```\nThese tests cover AC1.\n"
    assert files.parse_file_blocks(text) == {"test_main.py": "def test_x():\n    assert True\n"}


@pytest.mark.parametrize("bad", ["", ".", "./", "a/.."])
def test_safe_path_rejects_the_root_itself(tmp_path, bad):
    with pytest.raises(ValueError):
        files.safe_path(tmp_path, bad)


def test_write_files_refuses_empty_path_without_crashing(tmp_path):
    written, refused = files.write_files(tmp_path, {"": "x\n", ".": "y\n", "main.py": "m\n"}, freeze_tests=False)
    assert written == ["main.py"] and refused == ["", "."]


def test_read_tree_file_without_trailing_newline_keeps_next_header(tmp_path):
    (tmp_path / "a.py").write_text("x = 1", encoding="utf-8")
    (tmp_path / "b.py").write_text("y = 2\n", encoding="utf-8")
    assert files.parse_file_blocks(files.read_tree(tmp_path)) == {"a.py": "x = 1\n", "b.py": "y = 2\n"}


def test_read_tree_survives_non_utf8_and_skips_binary(tmp_path):
    (tmp_path / "latin.py").write_bytes(b"name = 'caf\xe9'\n")
    (tmp_path / "data.bin").write_bytes(b"\x00\x01\x02")
    tree = files.read_tree(tmp_path)
    assert "=== FILE: latin.py ===" in tree and "data.bin" not in tree
