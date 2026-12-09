"""End-to-end tests against a real Postgres with mocked HTTP."""

import datetime as dt
import json

import httpx
import py7zr
import respx

from rbt import catalog, prices
from rbt.collectors import bluesky, topdeck, youtube
from tests.test_parsers import CARD

CAT = 89


def _seed_catalog(conn, http):
    with respx.mock:
        respx.get("https://api.riftcodex.com/cards").mock(
            return_value=httpx.Response(200, json={"items": [CARD, {**CARD, "id": "u1", "name": "Annie, Fiery",
                                                                     "classification": {"type": "Unit"},
                                                                     "tcgplayer_id": None}],
                                                   "total": 2}))
        return catalog.sync_catalog(conn, http)


def test_catalog_sync_creates_entities_and_aliases(conn, http):
    assert _seed_catalog(conn, http) == 2
    aliases = {r[0] for r in conn.execute("SELECT alias FROM entity_alias")}
    assert {"jinx", "jinx loose cannon", "annie", "annie fiery"} <= aliases
    assert conn.execute("SELECT status, items FROM collector_run").fetchone() == ("ok", 2)


def _mock_tcgcsv(stamp="2026-12-09T20:00:00+00:00"):
    respx.get("https://tcgcsv.com/last-updated.txt").mock(return_value=httpx.Response(200, text=stamp))
    respx.get("https://tcgcsv.com/tcgplayer/categories").mock(return_value=httpx.Response(200, json={
        "success": True, "results": [{"categoryId": 1, "name": "Magic"}, {"categoryId": CAT, "name": "Riftbound"}]}))
    respx.get(f"https://tcgcsv.com/tcgplayer/{CAT}/groups").mock(return_value=httpx.Response(200, json={
        "success": True, "results": [{"groupId": 24344, "name": "Origins"}]}))
    respx.get(f"https://tcgcsv.com/tcgplayer/{CAT}/24344/products").mock(return_value=httpx.Response(200, json={
        "success": True, "results": [{"productId": 652771, "name": "Jinx - Loose Cannon", "cleanName": "Jinx Loose Cannon",
                                      "url": "https://www.tcgplayer.com/product/652771", "extendedData": []}]}))
    respx.get(f"https://tcgcsv.com/tcgplayer/{CAT}/24344/prices").mock(return_value=httpx.Response(200, json={
        "success": True, "results": [{"productId": 652771, "marketPrice": 12.5, "lowPrice": 10,
                                      "midPrice": 12, "highPrice": 20, "directLowPrice": None,
                                      "subTypeName": "Normal"}]}))


def test_price_sync_links_product_and_skips_when_unchanged(conn, http):
    _seed_catalog(conn, http)
    with respx.mock:
        _mock_tcgcsv()
        assert prices.sync_daily(conn, http, None, "Riftbound") == 1
        assert prices.sync_daily(conn, http, None, "Riftbound") == 0  # same last-updated stamp
    row = conn.execute("""SELECT p.ts, p.market, e.name FROM price_snapshot p
                          JOIN tcg_product t USING (product_id) JOIN entity e ON e.id = t.entity_id""").fetchone()
    assert row[0] == dt.date(2026, 12, 9) and float(row[1]) == 12.5 and row[2] == "Jinx, Loose Cannon"


def test_ambiguous_category_raises(http):
    with respx.mock:
        respx.get("https://tcgcsv.com/tcgplayer/categories").mock(return_value=httpx.Response(200, json={
            "success": True, "results": [{"categoryId": 1, "name": "Riftbound"}, {"categoryId": 2, "name": "Riftbound Sealed"}]}))
        try:
            prices.find_category_id(http, "Riftbound")
        except RuntimeError as exc:
            assert "TCGCSV_CATEGORY_ID" in str(exc)
        else:
            raise AssertionError("expected RuntimeError")


def test_backfill_reads_archive(conn, http, tmp_path):
    day = dt.date(2026, 1, 5)
    src = tmp_path / "src" / day.isoformat() / str(CAT) / "24344"
    src.mkdir(parents=True)
    (src / "prices").write_text(json.dumps({"success": True, "results": [
        {"productId": 652771, "marketPrice": 3.0, "subTypeName": "Normal"}]}))
    other = tmp_path / "src" / day.isoformat() / "1" / "7"
    other.mkdir(parents=True)
    (other / "prices").write_text(json.dumps({"success": True, "results": [{"productId": 1, "marketPrice": 9}]}))
    archive = tmp_path / "a.7z"
    with py7zr.SevenZipFile(archive, "w") as z:
        z.writeall(tmp_path / "src" / day.isoformat(), arcname=day.isoformat())

    with respx.mock:
        respx.get(prices.ARCHIVE_URL.format(date="2026-01-05")).mock(
            return_value=httpx.Response(200, content=archive.read_bytes()))
        respx.get(prices.ARCHIVE_URL.format(date="2026-01-06")).mock(return_value=httpx.Response(404))
        assert prices.backfill(conn, http, CAT, day, dt.date(2026, 1, 6), sleep=lambda s: None) == 1
        assert prices.backfill(conn, http, CAT, day, day, sleep=lambda s: None) == 0  # already loaded, not re-downloaded
    assert conn.execute("SELECT product_id, market FROM price_snapshot").fetchall() == [(652771, 3)]


def test_bluesky_collect_filters_and_tags(conn, http):
    _seed_catalog(conn, http)

    def post(rkey, text):
        return {"uri": f"at://did:plc:a/app.bsky.feed.post/{rkey}", "indexedAt": "2026-12-09T10:00:00Z",
                "author": {"did": "did:plc:a", "handle": "a.bsky.social"},
                "record": {"text": text, "createdAt": "2026-12-09T10:00:00Z"}, "likeCount": 1}

    with respx.mock:
        respx.get("https://public.api.bsky.app/xrpc/app.bsky.feed.searchPosts").mock(
            return_value=httpx.Response(200, json={"posts": [
                post("1", "Riftbound: Jinx legend is the best deck right now"),
                post("2", "jinx skin in league looks nice"),            # not relevant, dropped
            ]}))
        respx.get("https://public.api.bsky.app/xrpc/app.bsky.actor.getProfiles").mock(
            return_value=httpx.Response(200, json={"profiles": [
                {"did": "did:plc:a", "handle": "a.bsky.social", "followersCount": 250}]}))
        assert bluesky.collect(conn, http, ["riftbound"]) == 1
        assert bluesky.collect(conn, http, ["riftbound"]) == 0  # duplicates are not counted again
    assert conn.execute("SELECT count(*) FROM post").fetchone()[0] == 1
    names = {r[0] for r in conn.execute("SELECT e.name FROM mention m JOIN entity e ON e.id = m.entity_id")}
    assert names == {"Jinx, Loose Cannon"}
    assert conn.execute("SELECT followers FROM author").fetchone()[0] == 250


def test_youtube_collect(conn, http):
    _seed_catalog(conn, http)
    now = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    with respx.mock:
        respx.get("https://www.googleapis.com/youtube/v3/search").mock(return_value=httpx.Response(
            200, json={"items": [{"id": {"videoId": "v1"}}]}))
        respx.get("https://www.googleapis.com/youtube/v3/videos").mock(return_value=httpx.Response(200, json={
            "items": [{"id": "v1", "snippet": {"title": "Annie deck guide", "description": "Riftbound",
                                               "publishedAt": now, "channelId": "UC1"},
                       "statistics": {"viewCount": "10"}}]}))
        respx.get("https://www.googleapis.com/youtube/v3/channels").mock(return_value=httpx.Response(200, json={
            "items": [{"id": "UC1", "snippet": {"title": "Chan"}, "statistics": {"subscriberCount": "900"}}]}))
        respx.get("https://www.googleapis.com/youtube/v3/commentThreads").mock(return_value=httpx.Response(200, json={
            "items": [{"snippet": {"totalReplyCount": 0, "topLevelComment": {"id": "c1", "snippet": {
                "videoId": "v1", "textOriginal": "Jinx counters this", "publishedAt": now,
                "authorChannelId": {"value": "UC2"}, "likeCount": 2}}}}]}))
        assert youtube.collect(conn, http, "key", ["riftbound"]) == 2
    assert {r[0] for r in conn.execute("SELECT source FROM post")} == {"youtube_video", "youtube_comment"}


def test_youtube_skips_without_key(conn, http):
    assert youtube.collect(conn, http, None, ["riftbound"]) == 0


def test_topdeck_collect_stores_decks_without_player_names(conn, http):
    tournament = {
        "TID": "abc", "tournamentName": "Local Nexus Night", "startDate": 1765238400,
        "format": "Constructed",
        "standings": [
            {"decklist": "Legend:\n1 Jinx, Loose Cannon\nMain:\n3 Annie, Fiery\n", "wins": 4, "losses": 0,
             "draws": 0, "leader": "Jinx"},
            {"decklist": None, "wins": 0, "losses": 4},        # no list: skipped
            {"deckObj": {"Mainboard": {"Annie, Fiery": {"count": 2}}}, "wins": 2, "losses": 2},
        ],
    }
    with respx.mock:
        route = respx.post("https://topdeck.gg/api/v2/tournaments").mock(
            return_value=httpx.Response(200, json=[tournament]))
        assert topdeck.collect(conn, http, "key", ["Constructed"]) == 2
        assert topdeck.collect(conn, http, "key", ["Constructed"]) == 0
        sent = json.loads(route.calls[0].request.content)
        assert sent["game"] == "Riftbound" and "name" not in sent["columns"]
        assert route.calls[0].request.headers["Authorization"] == "key"
    rows = conn.execute("SELECT placement, legend, cards, players_count FROM deck_result ORDER BY placement").fetchall()
    assert [r[0] for r in rows] == [1, 3]
    assert rows[0][1] == "Jinx" and rows[0][3] == 3
    assert {"count": 3, "name": "Annie, Fiery", "section": "Main"} in rows[0][2]
    assert rows[1][2] == [{"count": 2, "name": "Annie, Fiery", "section": "Mainboard"}]


def test_bluesky_falls_back_then_asks_for_login(conn, http):
    with respx.mock:
        respx.get("https://public.api.bsky.app/xrpc/app.bsky.feed.searchPosts").mock(return_value=httpx.Response(403))
        alt = respx.get("https://api.bsky.app/xrpc/app.bsky.feed.searchPosts").mock(return_value=httpx.Response(403))
        try:
            bluesky.collect(conn, http, ["riftbound"])
        except bluesky.BlueskyAuthRequired as exc:
            assert "BLUESKY_APP_PASSWORD" in str(exc)
        else:
            raise AssertionError("expected BlueskyAuthRequired")
        assert alt.called
    assert "BLUESKY_APP_PASSWORD" in conn.execute("SELECT error FROM collector_run").fetchone()[0]


def test_bluesky_uses_app_password_session(conn, http):
    _seed_catalog(conn, http)
    with respx.mock:
        respx.post("https://bsky.social/xrpc/com.atproto.server.createSession").mock(
            return_value=httpx.Response(200, json={"accessJwt": "jwt"}))
        search = respx.get("https://bsky.social/xrpc/app.bsky.feed.searchPosts").mock(
            return_value=httpx.Response(200, json={"posts": []}))
        assert bluesky.collect(conn, http, ["riftbound"], "me.bsky.social", "app-pass") == 0
        assert search.calls[0].request.headers["Authorization"] == "Bearer jwt"


def test_backfill_waits_out_throttling(conn, http):
    waits = []
    with respx.mock:
        respx.get(prices.ARCHIVE_URL.format(date="2026-01-05")).mock(
            side_effect=[httpx.Response(429), httpx.Response(404)])
        assert prices.backfill(conn, http, CAT, dt.date(2026, 1, 5), dt.date(2026, 1, 5),
                               sleep=waits.append) == 0
    assert waits == [660, 15.0]


def test_backfill_gives_up_after_repeated_throttling(conn, http):
    with respx.mock:
        respx.get(prices.ARCHIVE_URL.format(date="2026-01-05")).mock(return_value=httpx.Response(429))
        try:
            prices.backfill(conn, http, CAT, dt.date(2026, 1, 5), dt.date(2026, 1, 5), sleep=lambda s: None)
        except RuntimeError as exc:
            assert "re-run backfill" in str(exc)
        else:
            raise AssertionError("expected RuntimeError")
