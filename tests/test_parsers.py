import datetime as dt
from decimal import Decimal

from rbt import catalog, prices
from rbt.collectors import bluesky, youtube

CARD = {
    "id": "abc123", "name": "Jinx, Loose Cannon", "riftbound_id": "OGN-202",
    "tcgplayer_id": "652771", "collector_number": 202,
    "classification": {"type": "Legend", "rarity": "Rare", "domain": ["Fury", "Chaos"]},
    "set": {"set_id": "OGN", "label": "Origins"},
    "metadata": {"clean_name": "Jinx Loose Cannon", "alternate_art": False},
}


def test_card_row():
    row = catalog.card_row(CARD)
    assert row["type"] == "legend"
    assert row["set_id"] == "ogn"
    assert row["tcgplayer_product_id"] == 652771
    assert row["domains"] == ["Fury", "Chaos"]


def test_items_envelopes():
    assert catalog._items([1]) == [1]
    assert catalog._items({"items": [1], "total": 1}) == [1]


def test_price_rows_rounds_and_keeps_subtype():
    rows = prices.price_rows(dt.date(2026, 12, 9), [
        {"productId": 5, "marketPrice": 1.234, "lowPrice": None, "midPrice": 2, "highPrice": 9.99,
         "directLowPrice": None, "subTypeName": "Foil"},
        {"marketPrice": 1},
    ])
    assert rows == [(dt.date(2026, 12, 9), 5, "tcgplayer", "Foil", Decimal("1.23"), None,
                     Decimal("2.00"), Decimal("9.99"), None)]


def test_parse_last_updated():
    stamp = prices.parse_last_updated("2026-12-09T20:06:31+0000\n".replace("+0000", "+00:00"))
    assert stamp.tzinfo is not None and stamp.date() == dt.date(2026, 12, 9)


def test_bluesky_to_post():
    item = {
        "uri": "at://did:plc:abc/app.bsky.feed.post/3kxyz", "indexedAt": "2026-12-09T10:00:00.000Z",
        "author": {"did": "did:plc:abc", "handle": "player.bsky.social"},
        "record": {"text": "Riftbound Jinx is great", "createdAt": "2026-12-09T09:59:00.000Z", "langs": ["en"]},
        "likeCount": 4, "repostCount": 1, "quoteCount": 2, "replyCount": 3,
    }
    post = bluesky.to_post(item, "riftbound")
    assert post.url == "https://bsky.app/profile/player.bsky.social/post/3kxyz"
    assert post.reposts == 3 and post.lang == "en"
    assert post.created_at == dt.datetime(2026, 12, 9, 9, 59, tzinfo=dt.timezone.utc)


def test_youtube_video_post():
    v = {"id": "vid1", "snippet": {"title": "Best Riftbound deck", "description": "desc",
                                   "publishedAt": "2026-12-08T12:00:00Z", "channelId": "UC1"},
         "statistics": {"viewCount": "1000", "likeCount": "50", "commentCount": "7"}}
    post = youtube.video_post(v, "riftbound")
    assert post.views == 1000 and post.likes == 50 and post.author_id == "UC1"


def test_parse_decklist_text_sections_and_urls():
    from rbt.collectors.topdeck import parse_decklist_text
    assert parse_decklist_text("https://example.com/deck") == []
    assert parse_decklist_text("Runes:\n6x Fury Rune\n") == [{"count": 6, "name": "Fury Rune", "section": "Runes"}]
