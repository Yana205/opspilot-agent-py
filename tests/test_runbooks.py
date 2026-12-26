"""Runbook retrieval."""

from __future__ import annotations

import pytest

from opspilot.evals import load_golden
from opspilot.runbooks import load_runbooks, search_runbooks, tokenize


def test_runbooks_are_parsed_with_front_matter() -> None:
    runbooks = {r.id: r for r in load_runbooks()}
    assert len(runbooks) == 7
    rollback = runbooks["bad-deploy-rollback"]
    assert rollback.title == "Error surge after a release"
    assert "rollback" in rollback.tags
    assert not rollback.body.startswith("---")


def test_tokenize_drops_stop_words_and_punctuation() -> None:
    assert tokenize("The HPA is at max-replicas!") == ["hpa", "max", "replicas"]


@pytest.mark.parametrize("scenario_id", list(load_golden()))
def test_the_true_root_cause_retrieves_the_expected_runbook_first(scenario_id: str) -> None:
    golden = load_golden()[scenario_id]
    hits = search_runbooks(golden.root_cause)
    assert hits[0].runbook.id == golden.expected_runbook
    assert hits == sorted(hits, key=lambda hit: hit.score, reverse=True)


def test_unrelated_query_returns_nothing() -> None:
    assert search_runbooks("zebra xylophone") == []
