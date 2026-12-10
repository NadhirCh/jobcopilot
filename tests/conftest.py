import os
from collections.abc import Iterator

import pytest
from sqlalchemy.orm import Session, sessionmaker

# Tests run on a temporary SQLite database: no Postgres and no network needed.
os.environ["DATABASE_URL"] = "sqlite://"
# Settings from the developer's own environment must not change test results.
for name in ("LLM_PROVIDER", "LLM_MODEL", "LETTER_PROVIDER", "LETTER_MODEL"):
    os.environ.pop(name, None)

from app.db import Base, get_engine  # noqa: E402  (after the environment is set)


@pytest.fixture
def session() -> Iterator[Session]:
    engine = get_engine()
    Base.metadata.create_all(engine)
    with sessionmaker(engine)() as s:
        yield s
    Base.metadata.drop_all(engine)
