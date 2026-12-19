from offbyone import last_item


def test_last_item() -> None:
    assert last_item([10, 20, 30]) == 30
