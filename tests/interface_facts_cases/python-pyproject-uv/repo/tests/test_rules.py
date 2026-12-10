import pytest
from acme_rules.testing import fixtures
from acme_pricing.rules import Rule


def test_rule():
    assert Rule()
