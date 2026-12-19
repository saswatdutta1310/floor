from sortorder import sort_versions


def test_sort_versions() -> None:
    assert sort_versions(["1.10.0", "1.2.0", "1.9.0"]) == ["1.2.0", "1.9.0", "1.10.0"]
