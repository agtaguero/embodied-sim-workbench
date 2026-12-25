from pathlib import Path

import pytest

from contracts.execution import Assignment

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture(scope="session")
def task():
    return Assignment.model_validate_json((FIXTURES / "task.json").read_bytes())
