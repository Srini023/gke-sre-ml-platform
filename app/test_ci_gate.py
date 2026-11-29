def test_ci_gate_drill():
    # Deliberately failing test: proves CI blocks a bad change. Never merge.
    assert 1 + 1 == 3
