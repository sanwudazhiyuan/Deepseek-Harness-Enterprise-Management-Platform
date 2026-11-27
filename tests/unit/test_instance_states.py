from platform_api.services.instances import can_serve, next_state_after_open


def test_running_matching_hash_serves():
    assert can_serve("running") is True
    assert can_serve("stale") is True
    assert can_serve("starting") is False


def test_open_transition_table():
    assert next_state_after_open("running", hash_matches=True) == "running"
    assert next_state_after_open("running", hash_matches=False) == "restart"
    assert next_state_after_open("stopped", hash_matches=True) == "start"
    assert next_state_after_open("error", hash_matches=True) == "start"
    assert next_state_after_open("provisioning", hash_matches=True) == "wait"
    assert next_state_after_open("starting", hash_matches=True) == "wait"
    assert next_state_after_open("stale", hash_matches=True) == "start"
    assert next_state_after_open("stale", hash_matches=False) == "start"
    assert next_state_after_open("unknown", hash_matches=True) == "wait"


def test_can_serve_rejects_non_servable_states():
    assert can_serve("stopped") is False
    assert can_serve("provisioning") is False
    assert can_serve("error") is False


def test_reset_profile_layer_keeps_sessions(tmp_path):
    from platform_api.services.instances import reset_profile_layer

    home = tmp_path / "home"
    (home / "profiles").mkdir(parents=True)
    (home / "profiles" / "web.yml").write_text("plugins: []\n", encoding="utf-8")
    (home / "sessions").mkdir()
    (home / "sessions" / "s.jsonl").write_text("{}\n", encoding="utf-8")

    reset_profile_layer(home)

    # A runtime-installed plugin lands in profiles/ and must not survive.
    assert not (home / "profiles").exists()
    assert (home / "sessions" / "s.jsonl").exists()
    # Idempotent: starting an instance whose home is fresh is normal.
    reset_profile_layer(home)
