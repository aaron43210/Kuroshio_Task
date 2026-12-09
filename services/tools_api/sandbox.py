# SQL Sandbox (the sql_readonly tool: last resort, two separate guards) - PRD 9.6
#
# Guard 1 (here): parse the statement; allow exactly one SELECT that reads only the 5 safe
#                 views, with no writes and no dangerous functions; force LIMIT 1000.
# Guard 2 (database): run it as copilot_sandbox, a user that can only SELECT those 5 views,
#                     in a read-only transaction stopped after 2 seconds.
# Either guard alone stops a write; both must fail for harm to happen.

import logging
import time

import psycopg
import sqlglot
from sqlglot import exp

logger = logging.getLogger(__name__)

ALLOWED_VIEWS = {'v_readings', 'v_agg_10m', 'v_agg_day', 'v_alerts', 'v_quality'}
BLOCKED_FUNCTION_PREFIXES = ('pg_', 'lo_', 'dblink', 'set_config', 'current_setting', 'query_to_xml',
                             'txid_', 'copy')
MAX_ROWS = 1000


class SandboxError(ValueError):
    """The statement was refused by the parser guard."""


def check_statement(statement):
    """Purpose: Guard 1 - decide whether a statement is a safe read of the allowed views.
    Arguments: statement - SQL text from the LLM.
    Returns: the statement wrapped with LIMIT 1000.
    Raises: SandboxError with the reason."""
    if not isinstance(statement, str) or statement.strip() == '':
        raise SandboxError('empty statement')
    try:
        parsed = sqlglot.parse(statement, read='postgres')
    except sqlglot.errors.ParseError as error:
        raise SandboxError('could not parse the SQL: ' + str(error).split('\n')[0]) from error
    parsed = [tree for tree in parsed if tree is not None]
    if len(parsed) != 1:
        raise SandboxError('exactly one statement is allowed')
    tree = parsed[0]

    # Only a query (SELECT, UNION of SELECTs, or WITH ... SELECT)
    if not isinstance(tree, (exp.Select, exp.Union, exp.Intersect, exp.Except)):
        raise SandboxError('only SELECT is allowed')
    for node in tree.walk():
        if isinstance(node, (exp.Insert, exp.Update, exp.Delete, exp.Create, exp.Drop, exp.Alter,
                             exp.Command, exp.Into, exp.Lock)):
            raise SandboxError('only reading is allowed (found ' + type(node).__name__ + ')')

    # Only the 5 views (names defined in a WITH clause are allowed too)
    cte_names = set()
    for cte in tree.find_all(exp.CTE):
        cte_names.add(cte.alias_or_name.lower())
    for table in tree.find_all(exp.Table):
        name = table.name.lower()
        if table.db and table.db.lower() not in ('', 'public'):
            raise SandboxError('schema ' + table.db + ' is not allowed')
        if name not in ALLOWED_VIEWS and name not in cte_names:
            raise SandboxError('table ' + name + ' is not allowed; use one of ' + ', '.join(sorted(ALLOWED_VIEWS)))

    # No dangerous functions
    for function in tree.find_all(exp.Func):
        name = function.sql_name().lower() if not isinstance(function, exp.Anonymous) else function.name.lower()
        for prefix in BLOCKED_FUNCTION_PREFIXES:
            if name.startswith(prefix):
                raise SandboxError('function ' + name + ' is not allowed')

    inner = tree.sql(dialect='postgres')
    return 'SELECT * FROM (' + inner + ') AS q LIMIT ' + str(MAX_ROWS)


def run(conn_factory, cfg, statement):
    """Purpose: Guard 1, then Guard 2, then return at most 1,000 rows marked ad-hoc.
    Arguments: conn_factory - context manager giving a copilot_sandbox connection."""
    from services.tools_api.query import QueryError
    started = time.perf_counter()
    try:
        safe_sql = check_statement(statement)
    except SandboxError as error:
        raise QueryError('sql_readonly refused: ' + str(error)) from error
    logger.info('sql_readonly: %s', safe_sql)
    try:
        with conn_factory() as conn, conn.transaction():
            cur = conn.cursor()
            cur.execute('SET TRANSACTION READ ONLY')
            cur.execute(safe_sql)
            rows = cur.fetchall()
    except psycopg.errors.QueryCanceled:
        raise QueryError('sql_readonly stopped after the time limit; narrow the query') from None
    except psycopg.Error as error:
        raise QueryError('sql_readonly failed: ' + str(error).split('\n')[0]) from error
    return {'ad_hoc': True, 'sql': safe_sql, 'rows': rows, 'row_count': len(rows),
            'note': 'ad-hoc query: not a verified tool; show the SQL with the answer',
            'query_ms': round((time.perf_counter() - started) * 1000.0, 1)}


if __name__ == "__main__":
    # Demo: one allowed and two refused statements
    print(check_statement('SELECT machine_id, avg(p_total) FROM v_readings GROUP BY 1'))
    for bad in ('DELETE FROM readings', 'SELECT * FROM readings'):
        try:
            check_statement(bad)
        except SandboxError as error:
            print('Refused:', error)
