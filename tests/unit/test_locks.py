from platform_api.services.locks import advisory_key


def test_advisory_key_is_stable_and_signed_64_bit():
    first = advisory_key("user", "project")
    second = advisory_key("user", "project")
    assert first == second
    assert -(2**63) <= first < 2**63


def test_advisory_key_separates_pairs():
    assert advisory_key("u1", "p1") != advisory_key("u1", "p2")
