from afk_investigator.awx import _configured_inspection_template_ids


def test_template_ids_require_positive_unique_configuration():
    ids = _configured_inspection_template_ids({
        "AFK_AWX_KUBERNETES_TEMPLATE_ID": "42",
        "AFK_AWX_OPENCODE_ACTIVITY_TEMPLATE_ID": "42",
        "AFK_AWX_OPENCODE_RUNNER_TEMPLATE_ID": "-1",
        "AFK_AWX_FASTAPI_GATEWAY_TEMPLATE_ID": " 71 ",
    })
    assert ids == {
        "kubernetes": 0, "opencode_activity": 0,
        "opencode_runner": 0, "fastapi_gateway": 71,
    }


def test_missing_or_malformed_ids_are_disabled():
    for value in ("", "0", "abc", "1.5", "１２", "9" * 100):
        ids = _configured_inspection_template_ids({
            "AFK_AWX_KUBERNETES_TEMPLATE_ID": value,
        })
        assert not any(ids.values())
