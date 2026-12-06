import os
from collections.abc import Iterator

import pytest
from sqlalchemy.orm import Session, sessionmaker

# Tests run on a temporary SQLite database: no Postgres and no network needed.
os.environ["DATABASE_URL"] = "sqlite://"

from app.db import Base, get_engine


@pytest.fixture
def session() -> Iterator[Session]:
    engine = get_engine()
    Base.metadata.create_all(engine)
    with sessionmaker(engine)() as s:
        yield s
    Base.metadata.drop_all(engine)
