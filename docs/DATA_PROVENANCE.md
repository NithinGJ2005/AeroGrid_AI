# Data Provenance & Directory Catalog Specification

## 1. Overview and Provenance
The internal corporate directory and 6-table enterprise relational catalog are stored in **PostgreSQL 16+** (with the `pgvector` extension enabled for unified hybrid RAG).
In an enterprise environment, these tables are synced from corporate identity providers, Human Resources Information Systems (HRIS), or automated ETL pipelines into PostgreSQL.

### System of Record Details
- **Database Engine**: PostgreSQL 16+ with `pgvector` (`alembic upgrade head`)
- **Sample Table Name**: `employee_directory` (`DB_CATALOG=sample`)
- **Enterprise Tables**: `departments`, `employees`, `leave_balances`, `it_tickets`, `engineering_services`, `budget_approvals` (`DB_CATALOG=enterprise`)
- **Catalog Query**: `directory.by_department` (`SELECT employee_id, display_name, department FROM employee_directory WHERE department = :department ORDER BY display_name LIMIT 100`)
- **Query Permission**: `database:read` (Available to all authorized employees)

---

## 2. Department Records & Exact Filtering
The sample `employee_directory` dataset contains records for the following distinct corporate departments:
1. **Engineering**: Alice Chen (`EMP-001`), Bob Smith (`EMP-002`)
2. **Product**: Carol Danvers (`EMP-003`)
3. **Human Resources**: David Miller (`EMP-004`)
4. **Finance**: Emma Watson (`EMP-005`)

### Department Filtering Invariants
- **No Silent Substitution**: If a user queries for "Data Engineering" (`department: "Data Engineering"`), the query returns **0 rows**. The assistant must faithfully state:
  > *"No matching records were found for the Data Engineering department in internal company records."*
- The assistant **must not** fabricate records, nor silently broaden the query to "Engineering" to return Alice Chen or Bob Smith.
- When querying "Engineering" (`department: "Engineering"`), the database matches Alice Chen and Bob Smith.

---

## 3. Provenance and Citation Accuracy
- **Database Citations**: When a database query returns authorized records, citations accurately attribute the data to:
  `postgresql [query: <query_id>]`
- **Empty Query Result**: When a database query returns 0 rows, **no citations are generated**, and no false source attribution is displayed.
- **Execution Badge**: The execution status badge in the chat UI displays the exact query executed (`directory.by_department` on internal PostgreSQL database) rather than misrepresenting database queries as document scans or vice-versa.
