from __future__ import annotations

from typing import TYPE_CHECKING

import sqlalchemy as sa
from sqlalchemy.orm import (
    DeclarativeBase, Mapped,
    mapped_column)

if TYPE_CHECKING:
    from acme_rules import types


class Base(DeclarativeBase):
    import zope.interface
    pass
