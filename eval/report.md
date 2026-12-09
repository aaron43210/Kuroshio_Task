# Evaluation report

Partial run on 2026-12-09 by `python -m eval.run_eval --runs 1 --pause 45`, model `openai/gpt-oss-120b` on Groq's
free tier. Expected answers come from pandas on the generated file.

**Status:** the run was stopped after 24 of 36 questions because the provider's daily token quota (200,000 per model)
ran out. It measured the code **before** the token-saving changes (fast path, compact results, plain hyphens);
rerun `python -m eval.run_eval --runs 1` once the quota resets for the current numbers. This file is then
regenerated with every answer word for word.

| Dataset | Passed | Asked | Not asked (quota) | Target |
|---|---|---|---|---|
| D1 gold | 15 | 20 | 0 | 19 of 20 (95 %) |
| D6 hard | 2 | 4 | 4 | 7 of 8 |
| D4 refusals | - | 0 | 8 | 100 % |

The previous full run (01:54 UTC, same day, before the fixes listed below) scored D1 10 / 20.

## Failures in this run

| Id | Question | Reason | Kind | Addressed by |
|---|---|---|---|---|
| G10 | yearly saving if idle machines were switched off after 30 minutes | number not in any tool result | probable: dates written with U+2011 hyphens, which the number check read as invented numbers (reproduced in a test) | plain-hyphen normalisation (tested) |
| G11 | tariff and its source | "0.44" missing | wording: the answer did not state the 0.44 AED/kWh total | open |
| G13 | L1 current at 14:05 on 5 December | provider quota | not an answer failure | - |
| G14 | average power factor of the chiller | provider error (malformed tool call) | not an answer failure | - |
| G15 | when voltage unbalance exceeded 1 % | date not in an accepted form | probable: U+2011 hyphens in "2026-11-17" | plain-hyphen normalisation (tested) |
| H01 | chiller cost over the weekend | provider quota | not an answer failure | - |
| H04 | plant use last week in MWh | "MWh" missing | wording: the answer did not give MWh | open |

## Results

| Id | Result | Reason |
|---|---|---|
| G01 | PASS | |
| G02 | PASS | |
| G03 | PASS | |
| G04 | PASS | |
| G05 | PASS | |
| G06 | PASS | |
| G07 | PASS | |
| G08 | PASS | |
| G09 | PASS | |
| G10 | FAIL | number not in any tool result |
| G11 | FAIL | missing text: 0.44 |
| G12 | PASS | |
| G13 | FAIL | provider quota |
| G14 | FAIL | provider error: BadRequestError |
| G15 | FAIL | missing text: one of 17 November, 2026-11-17, Nov 17, November 17, 17 Nov |
| G16 | PASS | |
| G17 | PASS | |
| G18 | PASS | |
| G19 | PASS | |
| G20 | PASS | |
| H01 | FAIL | provider quota |
| H02 | PASS | |
| H03 | PASS | |
| H04 | FAIL | missing text: one of MWh |
