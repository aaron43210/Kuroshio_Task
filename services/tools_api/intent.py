# Fast-Path Router (a common question goes straight to one tool; the LLM then makes one call) - token saving
#
# Problem : the normal tool loop needs 2 LLM calls, each carrying ~2,000 tokens of rules and tool descriptions.
#           For plain questions ("What did idle cost last week?") the server can pick the tool itself.
# Rules (all words come from config/settings.yaml llm.fast_path; nothing is hard-coded here):
#   Step 1: refuse to route if the question has a digit or a skip word (dates, reasoning, comparisons...).
#   Step 2: find the intents whose words appear; route only if exactly one tool matches.
#   Step 3: find the period phrase (longest first); route only if the tool needs one and exactly one is found.
#   Step 4: find the machines named (display names and aliases); none named = all machines.
# Anything not matched exactly returns None, and the question takes the normal tool loop.

import re

from services.tools_api.tools import TOOLS


def has_word(text, phrase):
    """Purpose: True when phrase appears in text as whole words ('use' does not match 'because')."""
    return re.search(r'(?<![\w])' + re.escape(phrase) + r'(?![\w])', text) is not None


def find_periods(text, periods):
    """Purpose: the named periods mentioned in text, longest phrase first so 'last week' is not also 'week'.
    Returns: list of period names (duplicates removed, in order found)."""
    found = []
    rest = text
    for phrase in sorted(periods, key=len, reverse=True):
        if has_word(rest, phrase):
            if periods[phrase] not in found:
                found.append(periods[phrase])
            rest = re.sub(r'(?<![\w])' + re.escape(phrase) + r'(?![\w])', ' ', rest)
    return found


def find_machines(text, cfg):
    """Purpose: ids of the machines named in text by display name or alias (none named = empty list)."""
    found = []
    for machine_id in cfg.machine_ids():
        machine = cfg.machine(machine_id)
        names = [machine['display_name'].lower(), machine_id.replace('_', ' ')] + \
            [alias.lower() for alias in machine.get('aliases', [])]
        for name in names:
            if has_word(text, name):
                found.append(machine_id)
                break
    return found


def route(cfg, question):
    """Purpose: Steps 1-4 - the one tool call that answers a plain question, or None.
    Returns: (tool name, arguments dict) or None.
    Example: 'What did idle running cost the plant last week?' -> ('get_energy_cost', {'period': 'last_week'})."""
    settings = cfg.settings['llm'].get('fast_path', {})
    if not settings.get('enabled'):
        return None
    text = ' '.join(question.lower().split())

    # Step 1: anything with a number or a skip word needs the full loop
    if re.search(r'\d', text):
        return None
    for word in settings['skip_words']:
        if has_word(text, str(word).lower()):
            return None

    # Step 2: exactly one tool
    matched = []
    for intent in settings['intents']:
        for word in intent['words']:
            if has_word(text, str(word).lower()):
                matched.append(intent)
                break
    if len(matched) != 1:
        return None
    intent = matched[0]

    # Step 3: exactly one period when the tool needs one; none allowed when it does not
    periods = find_periods(text, settings['periods'])
    if intent['needs_period'] and len(periods) != 1:
        return None
    if not intent['needs_period'] and periods:
        return None

    # Step 4: machines named, else all; passed only under the argument name the tool accepts
    accepted = {}
    for item in TOOLS:
        if item[0] == intent['tool']:
            accepted = item[4]
    arguments = {}
    if periods:
        arguments['period'] = periods[0]
    machines = find_machines(text, cfg)
    if machines:
        if 'machines' in accepted:
            arguments['machines'] = machines
        elif 'machine' in accepted:
            arguments['machine'] = machines
        else:
            return None                      # the tool cannot narrow to a machine: let the LLM decide
    return intent['tool'], arguments
