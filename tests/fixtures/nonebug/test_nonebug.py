from nonebug import display_name


def test_display_name_present() -> None:
    assert display_name({"name": "  Ada  "}) == "Ada"


def test_display_name_none() -> None:
    assert display_name({"name": None}) == "Anonymous"


def test_display_name_missing() -> None:
    assert display_name({}) == "Anonymous"
