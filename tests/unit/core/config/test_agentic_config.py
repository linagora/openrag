"""Unit tests for ``core.config.agentic``: what an agent profile may say, and the shipped one."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from core.config.agentic import DEFAULT_AGENT_TOOLS, AgenticConfig, AgentProfileConfig
from pydantic import ValidationError


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("temperature", -0.1),
        ("temperature", 2.1),
        ("max_tool_rounds", 0),
        ("max_tool_rounds", 21),
        ("full_passages", -1),
        ("full_passages", 21),
        ("tools", []),
    ],
)
def test_a_profile_out_of_bounds_is_refused(field, value):
    with pytest.raises(ValidationError, match=field):
        AgentProfileConfig(**{field: value})


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("temperature", 0),
        ("temperature", 2),
        ("temperature", None),
        ("max_tool_rounds", 1),
        ("max_tool_rounds", 20),
        ("full_passages", 0),
        ("full_passages", 20),
    ],
)
def test_a_profile_at_its_bounds_is_accepted(field, value):
    assert getattr(AgentProfileConfig(**{field: value}), field) == value


def test_a_tool_name_is_not_checked_by_the_config():
    assert AgentProfileConfig(tools=["no_such_tool"]).tools == ["no_such_tool"]


def test_the_default_profile_must_name_a_profile():
    with pytest.raises(ValidationError, match="agentic.default_profile 'legal' is not a profile"):
        AgenticConfig(default_profile="legal")
    assert AgenticConfig(default_profile="legal", profiles={"legal": AgentProfileConfig()}).default_profile == "legal"


def test_the_shipped_config_offers_exactly_the_default_tools():
    shipped = yaml.safe_load((Path(__file__).parents[4] / "conf" / "config.yaml").read_text())["agentic"]

    config = AgenticConfig(**shipped)

    assert config.profiles[config.default_profile].tools == list(DEFAULT_AGENT_TOOLS)
    assert config.profiles[config.default_profile] == AgentProfileConfig()
