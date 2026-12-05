"""Keep the network denominators independent from coverage and false claims."""

from scripts.network_baseline import score


def test_network_quality_counts_known_unknown_and_unattempted_separately():
    expected = {
        "one": "open",
        "two": "refused",
        "three": "open",
        "outside": "open",
        "negative": "$unknown",
        "unspecified": None,
    }
    truth = {
        "input_revision": "fixture-test",
        "corpus_revision": "truth-test",
        "cases": {
            name: dict(split="test", planned=name != "outside", expected={"endpoint": field})
            for name, field in expected.items()
        },
    }
    snapshot = {
        "input_revision": "fixture-test",
        "runner": {"system": "Linux"},
        "platform": {},
        "cases": {
            "one": {"observation": {"state": "open", "attempts": 1}},
            "two": {"observation": {"state": "open", "attempts": 1}},
            "three": {"observation": {"state": "unknown", "attempts": 1}},
            "outside": {"observation": None},
            "negative": {"observation": {"state": "open", "attempts": 1}},
            "unspecified": {"observation": {"state": "unknown", "attempts": 1}},
        },
    }
    measured = score(truth, snapshot, {"family": "Linux"})
    endpoint = measured["fields"]["endpoint"]
    assert sum(endpoint["counts"].values()) == endpoint["known_total"] == 4
    assert endpoint["counts"] == dict(correct=1, incorrect=1, unknown=1, not_attempted=1)
    assert endpoint["determinate_accuracy"] == dict(numerator=1, denominator=2, value=0.5)
    assert endpoint["expected_unknown"] == dict(
        total=1, kept_unknown=0, false_assertions=1, not_attempted=0
    )
    assert endpoint["no_truth"] == 1
    assert measured["coverage"] == dict(numerator=5, denominator=5, value=1.0)
    assert measured["fields"]["os_family"]["determinate_accuracy"] == dict(
        numerator=0, denominator=0, value=None
    )
