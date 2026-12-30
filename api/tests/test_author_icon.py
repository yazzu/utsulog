from main import OWNER_CHANNEL_ID, calculate_author_icon_url


def test_calculate_author_icon_url_returns_url_only_for_channel_owner():
    assert calculate_author_icon_url(OWNER_CHANNEL_ID) == (
        f"http://localhost/author-icons/{OWNER_CHANNEL_ID}.webp"
    )


def test_calculate_author_icon_url_returns_empty_for_viewers_and_missing_id():
    assert calculate_author_icon_url("UC_SOME_VIEWER_CHANNEL") == ""
    assert calculate_author_icon_url("") == ""
    assert calculate_author_icon_url(None) == ""
