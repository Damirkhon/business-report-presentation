from slides import deck_url


def test_deck_url() -> None:
    assert deck_url("abc123") == "https://docs.google.com/presentation/d/abc123/edit"
