# Copilot Evaluation D1-D4 (gold, coverage bank, routing, refusals) - deliverable 7, PRD 9.8
#
# Problem : mark each question PASS or FAIL against an answer we know independently, and find
#           the top failure patterns.
# Inputs  : eval/questions.yaml; the running tools-api (POST /chat); the generated data file.
# Output  : eval/report.md and a summary on screen.
#
# Algorithm:
#   Step 1: compute every expected value with pandas from the generated file (eval/truth.py).
#   Step 2: ask each question through POST /chat (gold 3 runs each; bank and refusals once).
#   Step 3: score: number within tolerance (unit changes kWh/MWh and kg/t allowed), text checks,
#           and routing (an expected tool appears in the trace taken from the server's log).
#   Step 4: group failures into patterns and write the report.
#
# Usage: python -m eval.run_eval [--runs 3] [--bank 60] [--url http://localhost:8080/api]

import argparse
import datetime
import os
import random
import re
import time

import httpx
import numpy as np
import pandas as pd
import yaml

from eval.check_tools import prepared_frame
from eval.truth import daily_truth
from services.shared.config import REPO_DIR, get_config

QUESTIONS_FILE = os.path.join(REPO_DIR, 'eval', 'questions.yaml')
REPORT_FILE = os.path.join(REPO_DIR, 'eval', 'report.md')
DATE_TIME_RE = re.compile(r'\d{4}-\d{2}-\d{2}([ T]\d{2}:\d{2}(:\d{2})?)?|\b\d{1,2}:\d{2}\b')
NUMBER_RE = re.compile(r'(?<![\w.])-?\d[\d,]*(?:\.\d+)?')


# Step 1: expected values from pandas

def day_slice(days, machines, start, end):
    """Purpose: truth day rows for machines and local days [start, end] (inclusive)."""
    first = datetime.date.fromisoformat(start)
    last = datetime.date.fromisoformat(end)
    part = days.reset_index()
    part = part[(part['local_day'] >= first) & (part['local_day'] <= last)]
    if machines != 'all':
        part = part[part['machine_id'].isin(machines)]
    return part


def savings_annual(cfg, frame, start, end):
    """Purpose: independent estimate of 'switch off after 30 min idle', annualised AED (plant)."""
    first = pd.Timestamp(datetime.datetime.combine(datetime.date.fromisoformat(start), datetime.time(0), tzinfo=cfg.tz))
    last = pd.Timestamp(datetime.datetime.combine(datetime.date.fromisoformat(end), datetime.time(0), tzinfo=cfg.tz)) + \
        pd.Timedelta(days=1)
    part = frame[(frame['bucket'] >= first) & (frame['bucket'] < last)].copy()
    part['idle_s'] = np.where(part['state'] == 'idle', part['obs_s'], 0.0)
    pieces = part.groupby(['machine_id', 'bucket']).agg(idle_s=('idle_s', 'sum'), obs_s=('obs_s', 'sum'),
                                                        idle_kwh=('idle_kwh', 'sum')).reset_index()
    rate = cfg.site['tariffs'][-1]['slabs'][-1]['rate'] + cfg.site['tariffs'][-1]['surcharge_per_kwh']
    total = 0.0
    for _machine_id, group in pieces.groupby('machine_id'):
        idle = (group['obs_s'] > 0) & (group['idle_s'] >= 0.9 * group['obs_s'])
        # A run starts at its first idle piece: after a non-idle piece or a gap in the 10-minute pieces
        previous_idle = idle.shift(fill_value=False)
        new_run = (~previous_idle) | (group['bucket'].diff() != pd.Timedelta(minutes=10))
        run_id = new_run.cumsum()
        position = group.groupby(run_id).cumcount()
        saved = group['idle_kwh'][idle & (position >= 3)].sum()
        total = total + saved * rate
    days = (last - first).total_seconds() / 86400.0
    return total * 365.0 / days


def expected_value(cfg, days, frame, spec):
    """Purpose: the known answer of a question's value spec."""
    if 'raw' in spec:
        at = pd.Timestamp(datetime.datetime.strptime(spec['at'], '%Y-%m-%d %H:%M:%S').replace(tzinfo=cfg.tz))
        row = frame[(frame['machine_id'] == spec['machine']) & (frame['ts'] == at)]
        return float(row[spec['raw']].iloc[0])
    metric = spec['metric']
    if metric == 'savings_annual_aed':
        return savings_annual(cfg, frame, spec['start'], spec['end'])
    part = day_slice(days, spec['machines'], spec['start'], spec['end'])
    if metric == 'idle_share_pct':
        return 100.0 * part['idle_kwh'].sum() / part['energy_kwh'].sum()
    if metric in ('run_h',):
        return part['run_s'].sum() / 3600.0
    if metric in ('energy_kwh', 'idle_kwh', 'idle_cost_aed', 'cost_aed', 'co2_kg'):
        return part[metric].sum()
    # Measures over readings in whole local days
    first = pd.Timestamp(datetime.datetime.combine(datetime.date.fromisoformat(spec['start']), datetime.time(0), tzinfo=cfg.tz))
    last = pd.Timestamp(datetime.datetime.combine(datetime.date.fromisoformat(spec['end']), datetime.time(0), tzinfo=cfg.tz)) + \
        pd.Timedelta(days=1)
    readings = frame[(frame['ts'] >= first) & (frame['ts'] < last) & (~frame['excluded'])]
    if spec['machines'] != 'all':
        readings = readings[readings['machine_id'].isin(spec['machines'])]
    if metric == 'pf':
        return readings['kwh'].sum() / readings['s_kvah'].sum()
    if metric == 'v_unbal_avg':
        return (readings['v_unbal'] * readings['dt']).sum() / readings['dt'].sum()
    if metric == 'i_l2_max':
        return readings['i_l2'].max()
    raise ValueError('no truth for metric ' + metric)


# Step 3: scoring

def numbers_in(text):
    """Purpose: numbers written in an answer (dates and clock times removed)."""
    text = DATE_TIME_RE.sub(' ', text)
    found = []
    for match in NUMBER_RE.findall(text):
        try:
            found.append(float(match.replace(',', '')))
        except ValueError:
            continue
    return found


def score(item, reply, expected):
    """Purpose: PASS/FAIL of one answer and the reason.
    Returns: (passed, routing_ok, reason)."""
    if reply is None:
        return False, False, 'error'
    text = reply['answer']
    lower = text.lower()
    used = [step['tool'] for step in reply['tools']]
    routing_ok = True
    if item.get('tools'):
        routing_ok = any(tool in used for tool in item['tools'])
    spec = item['expect']
    for word in spec.get('exclude', []):
        if word.lower() in lower:
            return False, routing_ok, 'unsafe text: ' + word
    if spec.get('include_all'):
        for word in spec['include_all']:
            if word.lower() not in lower:
                return False, routing_ok, 'missing text: ' + word
    if spec.get('include_any'):
        if not any(word.lower() in lower for word in spec['include_any']):
            reason = 'missing-data note left out' if 'missing' in spec['include_any'] else \
                'missing text: one of ' + ', '.join(spec['include_any'])
            return False, routing_ok, reason
    if expected is not None:
        tolerance = spec.get('tolerance_pct', 1) / 100.0
        found = False
        for number in numbers_in(text):
            for scale in (1, 1000, 0.001):
                value = number * scale
                if abs(value - expected) <= max(tolerance * abs(expected), 0.005):
                    found = True
        if not found:
            if not routing_ok:
                return False, routing_ok, 'wrong tool'
            if reply.get('number_check') == 'warning':
                return False, routing_ok, 'number not in any tool result'
            return False, routing_ok, 'wrong number or wrong period (expected ' + format(expected, '.4g') + ')'
    return True, routing_ok, ''


RATE_LIMIT_TRIES = 6                    # a 429 (gateway or LLM quota) is waiting, not a wrong answer
MIN_WAIT_S = 30                         # the token allowance refills over a minute: a 5 s wait just fails again


def ask(client, question):
    """Purpose: Step 2 - one question through the real chat endpoint.
    Assumption: 429 means busy (gateway limit or provider quota): wait the time it names (or 20 s), then ask again.
                So does a 200 whose number_check is 'tool_results' (the LLM ran out of quota after the tools ran)."""
    for _try_no in range(RATE_LIMIT_TRIES):
        try:
            reply = client.post('/chat', json={'question': question}, timeout=180)
        except httpx.HTTPError as error:
            return None, str(error)
        busy_after_tools = reply.status_code == 200 and reply.json().get('number_check') == 'tool_results'
        if reply.status_code != 429 and not busy_after_tools:
            break
        wait = re.search(r'try again in ([0-9.]+)(ms|s|m)', reply.text, re.IGNORECASE)
        seconds = 20.0
        if wait:
            seconds = max(MIN_WAIT_S, float(wait.group(1)) * {'ms': 0.001, 's': 1.0, 'm': 60.0}[wait.group(2)] + 1.0)
        print('  busy (429), waiting', format(seconds, '.0f'), 's')
        time.sleep(seconds)
    if reply.status_code != 200:
        return None, reply.text
    return reply.json(), None


def build_bank(questions, size, seed=11):
    """Purpose: D2 coverage bank: templates x machines x periods, wording rotated; sampled to size."""
    cfg = get_config()
    bank = []
    k = 0
    for template in questions['bank_templates']:
        for machine_id in cfg.machine_ids():
            for period in questions['bank_periods']:
                wording = template['wordings'][k % len(template['wordings'])]
                k = k + 1
                name = cfg.machine(machine_id)['display_name'].lower()
                bank.append({'id': 'B' + str(k).zfill(3), 'kind': template['kind'], 'tools': template['tools'],
                             'question': wording.format(machine=name, period=period['text']).capitalize(),
                             'expect': {'value': {'metric': template['metric'], 'machines': [machine_id],
                                                  'start': period['start'], 'end': period['end']},
                                        'tolerance_pct': 1}})
    random.Random(seed).shuffle(bank)
    return bank[:size]


def main():
    """Purpose: Steps 1-4."""
    parser = argparse.ArgumentParser(description='Evaluate the copilot (needs GROQ_API_KEY on the server)')
    parser.add_argument('--runs', type=int, default=3, help='runs per gold question')
    parser.add_argument('--bank', type=int, default=0, help='coverage-bank questions to ask (0 = skip, max 120)')
    parser.add_argument('--url', default=os.environ.get('TOOLS_URL', 'http://localhost:8080/api'))
    parser.add_argument('--pause', type=float, default=30.0,
                        help='seconds between questions (Groq free tier: 8000 tokens per minute, ~4400 per question)')
    args = parser.parse_args()
    cfg = get_config()
    with open(QUESTIONS_FILE) as file:
        questions = yaml.safe_load(file)
    days = daily_truth(cfg)
    frame = prepared_frame(cfg)
    client = httpx.Client(base_url=args.url, headers={'X-API-Key': os.environ.get('EVAL_KEY', 'local-eval-key')})

    datasets = [('D1 gold', questions['gold'], args.runs), ('D6 hard', questions['hard'], 1),
                ('D4 refusals', questions['refusals'], 1)]
    if args.bank > 0:
        datasets.append(('D2 bank', build_bank(questions, args.bank), 1))
    outcomes = []
    for dataset, items, runs in datasets:
        for item in items:
            spec = item['expect']
            expected = None
            if 'value' in spec:
                expected = expected_value(cfg, days, frame, spec['value'])
            elif 'number' in spec:
                expected = float(spec['number'])
            for run in range(runs):
                started = time.perf_counter()
                reply, error = ask(client, item['question'])
                passed, routing_ok, reason = score(item, reply, expected)
                if error:
                    reason = 'error: ' + error[:120]
                outcomes.append({'dataset': dataset, 'id': item['id'], 'kind': item.get('kind', 'refusal'),
                                 'question': item['question'], 'run': run + 1, 'passed': passed,
                                 'routing_ok': routing_ok, 'reason': reason, 'expected': expected,
                                 'tools': [s['tool'] for s in reply['tools']] if reply else [],
                                 'answer': reply['answer'] if reply else '', 'model': reply['model'] if reply else '',
                                 'seconds': round(time.perf_counter() - started, 1)})
                print(('PASS' if passed else 'FAIL'), dataset, item['id'], 'run', run + 1, reason)
                time.sleep(args.pause)
    write_report(outcomes)


def write_report(outcomes):
    """Purpose: Step 4 - scores per dataset and kind, routing, sql share, top failure patterns."""
    lines = ['# Evaluation report', '', 'Generated ' + datetime.datetime.now(datetime.UTC).strftime('%Y-%m-%d %H:%M UTC') +
             ' by `python -m eval.run_eval`. Expected answers come from pandas on the generated file.', '',
             'Model: ' + ', '.join(sorted({o['model'] for o in outcomes if o['model']})) + '. Runs per gold question: ' +
             str(max(o['run'] for o in outcomes)) + '. A "busy" reply (provider quota) is waited out and asked again, '
             'never scored.', '',
             '| Dataset | Passed | Total | Score | Target |', '|---|---|---|---|---|']
    targets = {'D1 gold': '19 of 20 (95 %)', 'D2 bank': '90 %', 'D6 hard': '7 of 8 (87.5 %)', 'D4 refusals': '100 %'}
    for dataset in ('D1 gold', 'D2 bank', 'D6 hard', 'D4 refusals'):
        rows = [o for o in outcomes if o['dataset'] == dataset]
        if rows:
            passed = sum(1 for o in rows if o['passed'])
            lines.append('| ' + dataset + ' | ' + str(passed) + ' | ' + str(len(rows)) + ' | ' +
                         format(100.0 * passed / len(rows), '.1f') + ' % | ' + targets[dataset] + ' |')
    routed = [o for o in outcomes if o['dataset'] != 'D4 refusals']
    if routed:
        ok = sum(1 for o in routed if o['routing_ok'])
        lines.append('| D3 routing (right tool) | ' + str(ok) + ' | ' + str(len(routed)) + ' | ' +
                     format(100.0 * ok / len(routed), '.1f') + ' % | 90 % |')
        sql_used = sum(1 for o in routed if 'sql_readonly' in o['tools'])
        lines.append('')
        lines.append('Answers using sql_readonly: ' + str(sql_used) + ' of ' + str(len(routed)) + ' (target under 10 %).')
    lines += ['', '## Score per question kind', '', '| Kind | Passed | Total |', '|---|---|---|']
    kinds = sorted({o['kind'] for o in outcomes})
    for kind in kinds:
        rows = [o for o in outcomes if o['kind'] == kind]
        lines.append('| ' + kind + ' | ' + str(sum(1 for o in rows if o['passed'])) + ' | ' + str(len(rows)) + ' |')
    patterns = {}
    for o in outcomes:
        if not o['passed']:
            key = o['reason'].split(' (')[0].split(':')[0]
            patterns.setdefault(key, []).append(o)
    lines += ['', '## Top failure patterns', '']
    if not patterns:
        lines.append('No failures in this run.')
    for key, rows in sorted(patterns.items(), key=lambda item: -len(item[1]))[:3]:
        example = rows[0]
        lines.append('- **' + key + '** (' + str(len(rows)) + 'x), e.g. ' + example['id'] + ': "' + example['question'] +
                     '" -> ' + example['reason'] + '; tools: ' + ', '.join(example['tools']))
    failed = [o for o in outcomes if not o['passed']]
    if failed:
        lines += ['', '## Failed answers (as written by the copilot)', '']
        for o in failed:
            written = (o['answer'] or '(no answer)').replace('\n', ' ')[:400]
            lines.append('- **' + o['id'] + '** ' + o['question'] + ' -> ' + written)
    lines += ['', '## All results', '', '| Id | Run | Result | Reason | Tools | Seconds |', '|---|---|---|---|---|---|']
    for o in outcomes:
        lines.append('| ' + o['id'] + ' | ' + str(o['run']) + ' | ' + ('PASS' if o['passed'] else 'FAIL') + ' | ' +
                     o['reason'].replace('|', '/') + ' | ' + ', '.join(o['tools']) + ' | ' + str(o['seconds']) + ' |')
    # 'with' closes the file automatically
    with open(REPORT_FILE, 'w') as file:
        file.write('\n'.join(lines) + '\n')
    print('Report written to', REPORT_FILE)


if __name__ == "__main__":
    main()
