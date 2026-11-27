"""Frontmatter validation: error translation and CRLF tolerance."""

from __future__ import annotations

import pytest

from platform_api.services.skills import validate_skill_markdown


def test_valid_frontmatter():
    meta = validate_skill_markdown("---\nname: reviewer\ndescription: Reviews\n---\nBody")
    assert meta == {"name": "reviewer", "description": "Reviews"}


def test_crlf_frontmatter_accepted():
    content = "---\r\nname: reviewer\r\ndescription: Reviews\r\n---\r\nBody"
    meta = validate_skill_markdown(content)
    assert meta == {"name": "reviewer", "description": "Reviews"}


@pytest.mark.parametrize(
    "content",
    [
        "---\nname: [\ndescription: d\n---\nBody",
        "---\n\tname: r\ndescription: d\n---\nBody",
        "---\nname: !!python/object/apply:os.system ['x']\ndescription: d\n---\nBody",
    ],
)
def test_malformed_yaml_translated_to_value_error(content: str):
    # yaml.YAMLError subclasses are not ValueError; they must be translated so
    # callers map them to a 400 through their existing ValueError branch.
    with pytest.raises(ValueError, match="malformed YAML"):
        validate_skill_markdown(content)


def test_deep_nesting_translated_to_value_error():
    content = "---\nname: " + "[" * 5000 + "]" * 5000 + "\ndescription: d\n---\nBody"
    with pytest.raises(ValueError, match="nesting is too deep"):
        validate_skill_markdown(content)


def test_missing_frontmatter_is_value_error():
    with pytest.raises(ValueError, match="frontmatter"):
        validate_skill_markdown("no frontmatter here")
