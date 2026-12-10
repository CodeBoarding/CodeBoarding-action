import os
import json, yaml
import requests
from attrs import define, field as attr_field
from acme_rules.engine import (
    Rule as BaseRule,
    evaluate,
)
# import fake_comment_mod
NOTE = "import fake_string_mod"


@define
class Rule(BaseRule):
    name: str = attr_field(default="")

    def check(self):
        import acme_utils.checks
        return acme_utils.checks.ok(self) and evaluate(self)


try:
    import ujson as fastjson
except ImportError:
    fastjson = json

if os.environ.get("ACME_DEBUG"):
    from typing_extensions import override
