from rbt.text import AliasIndex, aliases_for_name, is_relevant, mentions_riftbound, normalize


def test_normalize_strips_accents_and_apostrophes():
    assert normalize("Kai’Sa — Daughter of the Void!") == "kaisa daughter of the void"
    assert normalize("Pokémon") == "pokemon"


def test_aliases_for_name_adds_head_before_comma():
    assert aliases_for_name("Jinx, Loose Cannon") == {"jinx loose cannon", "jinx"}


def test_alias_index_prefers_longest_match_and_shared_alias():
    idx = AliasIndex([("jinx loose cannon", 1), ("jinx", 1), ("jinx", 2), ("loose cannon", 3)])
    found = idx.find("Jinx, Loose Cannon is busted. Also jinx unit")
    assert found == {"jinx loose cannon": {1}, "jinx": {1, 2}}


def test_alias_index_word_boundaries():
    idx = AliasIndex([("vi", 1), ("annie", 2)])
    assert idx.find("victory for annie") == {"annie": {2}}


def test_relevance_filter():
    idx = AliasIndex([("jinx", 1), ("annie", 2)])
    assert mentions_riftbound("Loving #RiftboundTCG today")
    assert is_relevant("New Riftbound deck tech", idx)
    assert is_relevant("jinx into annie is rough", idx)       # two catalog names
    assert not is_relevant("jinx skin in league is nice", idx)  # one name, no game keyword
