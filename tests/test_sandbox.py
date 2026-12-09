# Tests for the sql_readonly parser guard and the chat number check
import pytest

from services.tools_api.chat import collect_numbers, unsupported_numbers
from services.tools_api.sandbox import SandboxError, check_statement


def test_select_on_views_is_allowed_and_limited():
    safe = check_statement('SELECT machine_id, avg(p_total) FROM v_readings GROUP BY 1')
    assert safe.endswith('LIMIT 1000')


def test_with_clause_is_allowed():
    check_statement('WITH x AS (SELECT * FROM v_agg_day) SELECT count(*) FROM x')


@pytest.mark.parametrize('statement', ['DELETE FROM readings', 'SELECT * FROM readings', 'DROP TABLE alerts',
                                       'SELECT 1; SELECT 2', 'SELECT pg_sleep(10)', 'SELECT * FROM pg_user',
                                       'UPDATE alerts SET is_open = false', 'SELECT * INTO t FROM v_alerts'])
def test_writes_tables_and_dangerous_functions_are_refused(statement):
    with pytest.raises(SandboxError):
        check_statement(statement)


def test_number_check_accepts_rounding_and_units_rejects_invented():
    allowed = []
    collect_numbers({'energy_kwh': 1234.567, 'share': 12.3456, 'when': '2026-11-20 14:05'}, allowed)
    assert unsupported_numbers('Energy 1,234.6 kWh (1.23 MWh), 12.35 % on 2026-11-20 14:05.', allowed, 'q') == []
    assert unsupported_numbers('It cost about 999 AED.', allowed, 'q') == ['999']


def test_number_check_rejects_risk_points_written_as_percent():
    # Regression: the LLM read "adds 40 risk points" as "the 40 % alert threshold"
    allowed = []
    collect_numbers({'ranking': [{'machine': 'cooling_pump', 'score': 90.1, 'reasons': [
        'current_unbalance critical alert: peak 12.86 % against a limit of 5.0 %, from 2026-11-30 05:00 '
        '(adds 40 risk points)']}]}, allowed)
    wrong = unsupported_numbers('Unbalance peaked at 12.86 %, above the 40 % alert threshold.', allowed, 'q')
    assert wrong == ['40 pct (tool result: 40 points)']
    right = 'Unbalance peaked at 12.86 % (limit 5.0 %), adding 40 risk points; score 90.1.'
    assert unsupported_numbers(right, allowed, 'q') == []


def test_number_check_rejects_energy_written_as_power():
    allowed = []
    collect_numbers({'energy_kwh': 1520.4, 'p_total_kw': 15.2}, allowed)
    assert unsupported_numbers('It used 1,520.4 kWh and draws 15.2 kW.', allowed, 'q') == []
    assert unsupported_numbers('It draws 1,520.4 kW.', allowed, 'q') == ['1,520.4 power (tool result: 1,520.4 energy)']


def test_number_check_allows_numbers_without_a_unit_and_english_words():
    allowed = []
    collect_numbers({'cost_aed': 3188.0}, allowed)
    assert unsupported_numbers('The line cost 3,188 dirhams, about 3,188 a week.', allowed, 'q') == []
