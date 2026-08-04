def test_public_api_is_importable() -> None:
    import ghost_deck

    assert ghost_deck.__doc__ == "Ghost Deck package."
    for name in ghost_deck.__all__:
        assert getattr(ghost_deck, name) is not None
