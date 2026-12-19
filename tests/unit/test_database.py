import pytest
from pydantic import BaseModel, Field
from sqlalchemy import Engine, text

from app.audit import InMemoryAuditSink
from app.auth.service import Identity
from app.db.catalog import QueryDefinition
from app.db.service import (
    DatabasePermissionError,
    DatabaseQueryService,
    QueryInputError,
    UnknownQueryError,
)


class Parameters(BaseModel):
    department: str = Field(min_length=1, max_length=50)


@pytest.fixture
def service(pg_clean: Engine):
    with pg_clean.begin() as connection:
        connection.execute(
            text(
                """
                INSERT INTO employee_directory (employee_id, display_name, department) VALUES
                    ('EMP-001', 'Alice Chen', 'Engineering'),
                    ('EMP-002', 'Bob Smith', 'Engineering')
                """
            )
        )
    catalog = {
        "directory.by_department": QueryDefinition(
            identifier="directory.by_department",
            statement=(
                "SELECT employee_id, display_name FROM employee_directory "
                "WHERE department = :department ORDER BY employee_id"
            ),
            parameter_model=Parameters,
        )
    }
    return DatabaseQueryService(pg_clean, catalog, InMemoryAuditSink(), max_result_rows=1, timeout_seconds=2)


def identity(*permissions: str) -> Identity:
    return Identity(subject="employee-1", roles=frozenset({"employee"}), permissions=frozenset(permissions))


def test_approved_parameterized_query_is_capped(service):
    result = service.execute("directory.by_department", {"department": "Engineering"}, identity("database:read"), "request-123")
    assert result.rows == [{"employee_id": "EMP-001", "display_name": "Alice Chen"}]
    assert result.truncated is True


def test_unknown_query_is_denied(service):
    with pytest.raises(UnknownQueryError):
        service.execute("DROP TABLE employee_directory", {}, identity("database:read"), "request-123")


def test_malformed_parameters_are_rejected(service):
    with pytest.raises(QueryInputError):
        service.execute("directory.by_department", {"department": ""}, identity("database:read"), "request-123")


def test_database_permission_is_enforced(service):
    with pytest.raises(DatabasePermissionError):
        service.execute("directory.by_department", {"department": "Engineering"}, identity(), "request-123")
