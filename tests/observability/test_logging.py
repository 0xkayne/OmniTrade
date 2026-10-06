"""Structured logging retains event time and caller context."""

import json
import logging

from src.observability.logging import JSONFormatter, get_structured_logger


def test_bound_context_is_merged_without_mutating_callsite(caplog):
    logger = get_structured_logger("omnitrade-test", intent_id="intent", venue="default")
    extra = {"venue": "override", "phase": "execute"}
    with caplog.at_level(logging.INFO):
        logger.info("submitted", extra=extra)
    record = caplog.records[-1]
    result = json.loads(JSONFormatter().format(record))
    assert result["intent_id"] == "intent"
    assert result["venue"] == "override" and result["phase"] == "execute"
    assert result["ts"] == record.created
    assert extra == {"venue": "override", "phase": "execute"}
