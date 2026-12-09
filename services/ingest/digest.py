# Morning Digest (the owner does not watch a dashboard: the plant reports to the owner once a day)
#
# Algorithm:
#   Step 1: read yesterday's cost and idle waste, the machine risk ranking, alerts nobody has handled and the
#           best saving - with the same tools the dashboard and the chat use, so the numbers always agree.
#   Step 2: write a short plain-text message with ONE action at the top.
#   Step 3: claim the day in the digests table (a restart never sends the same day twice), then deliver:
#           always a file in data/digests/; e-mail when SMTP_HOST is set; a webhook POST when DIGEST_WEBHOOK_URL
#           is set (Slack, Teams or a WhatsApp gateway that accepts {"text": ...}).

import datetime
import logging
import os
import smtplib
from email.message import EmailMessage
from pathlib import Path

import httpx

from services.shared.timeutil import local_day
from services.tools_api.tools import ToolContext, estimate_savings, get_alerts, get_energy_cost, rank_machine_risk

logger = logging.getLogger(__name__)
DIGEST_DIR = Path(__file__).resolve().parents[2] / 'data' / 'digests'     # repository root / data / digests
VERDICT = {'critical': 'Act today', 'warning': 'Check soon'}


def money(value):
    """Purpose: a whole amount with thousands separators ('1,234')."""
    return format(value or 0, ',.0f')


def build_digest(conn, cfg):
    """Purpose: Steps 1-2 - the digest text for yesterday (relative to the newest reading).
    Returns: (day, text) - day is the local date the digest reports on.
    Assumption: the data has at least one complete day."""
    ctx = ToolContext(cfg, conn)
    cost = get_energy_cost(ctx, period='yesterday')
    risk = rank_machine_risk(ctx)
    recent = get_alerts(ctx, period='last_7_days')
    savings = estimate_savings(ctx, period='last_7_days')
    day = datetime.date.fromisoformat(cost['provenance']['range_used'][0][:10])
    dashboard = os.environ.get('DASHBOARD_URL', 'http://localhost:8080')

    def name(machine_id):
        return cfg.machine(machine_id)['display_name']

    # Step 2: one action first - the worst machine if any needs attention, else the biggest easy saving
    worst = risk['ranking'][0]
    if worst['health'] in VERDICT:
        action = (VERDICT[worst['health']] + ': ' + name(worst['machine']) + ' - ' + worst['reasons'][0] + '.\n'
                  'Open ' + dashboard + '/machines/' + worst['machine'] + ' and mark the alert as handled once checked.')
    else:
        best = max(savings['rows'], key=lambda row: row['annualised_aed'])
        action = ('No machine needs attention. Easiest saving: switch the ' + name(best['machine']) +
                  ' off when it is idle (' + savings['rule'] + '): about ' + money(best['annualised_aed']) + ' ' +
                  cfg.site['currency'] + ' a year.')

    total = cost['plant_total']
    if total['energy_kwh'] > 0:
        yesterday = ('Yesterday: ' + money(total['energy_kwh']) + ' kWh, ' + money(total['cost_aed']) + ' ' +
                     cfg.site['currency'] + ' (before VAT); ' + money(total['idle_cost_aed']) + ' ' +
                     cfg.site['currency'] + ' (' + format(total['idle_share_of_energy_pct'], '.0f') +
                     ' % of the energy) on machines left idle.')
    else:
        yesterday = 'Yesterday: no readings were received from any machine. Check the meters and the network.'
    unhandled = [a for a in recent['alerts'] if a['severity'] in VERDICT and not a['acknowledged']]
    lines = [cfg.site['display_name'] + ' - morning report for ' + day.strftime('%a %d %b %Y'),
             '',
             action,
             '',
             yesterday,
             'Alerts in the last 7 days not yet marked as handled: ' + str(len(unhandled)) + '.']
    low = [row for row in cost['rows'] if row.get('coverage_pct') is not None
           and row['coverage_pct'] < cfg.settings['reporting']['low_coverage_pct']]
    if low:
        lines.append('Data missing yesterday for: ' + ', '.join(name(row['machine']) + ' (' +
                                                                  format(row['coverage_pct'], '.0f') + ' % received)'
                                                                  for row in low) + '.')
    lines.extend(['', 'Dashboard: ' + dashboard])
    return day, '\n'.join(lines)


def send_email(text, subject):
    """Purpose: e-mail the digest when SMTP_HOST is set. Returns True when sent."""
    host = os.environ.get('SMTP_HOST')
    if not host:
        return False
    message = EmailMessage()
    message['Subject'] = subject
    message['From'] = os.environ.get('DIGEST_FROM', 'plant-copilot@localhost')
    message['To'] = os.environ['DIGEST_TO']
    message.set_content(text)
    # 'with' closes the connection automatically
    with smtplib.SMTP(host, int(os.environ.get('SMTP_PORT', '587')), timeout=20) as smtp:
        if os.environ.get('SMTP_STARTTLS', 'true').lower() == 'true':
            smtp.starttls()
        if os.environ.get('SMTP_USER'):
            smtp.login(os.environ['SMTP_USER'], os.environ.get('SMTP_PASSWORD', ''))
        smtp.send_message(message)
    return True


def send_webhook(text):
    """Purpose: POST {"text": digest} when DIGEST_WEBHOOK_URL is set. Returns True when accepted."""
    url = os.environ.get('DIGEST_WEBHOOK_URL')
    if not url:
        return False
    response = httpx.post(url, json={'text': text}, timeout=10)
    response.raise_for_status()
    return True


def deliver(conn, day, text, resend=False):
    """Purpose: Step 3 - claim the day, then write the file and send to the channels that are set up.
    Returns: list of channels used, or None when this day was already sent (and resend is False)."""
    with conn.transaction():
        claimed = conn.execute('INSERT INTO digests (day, body, channels) VALUES (%s, %s, %s) '
                               'ON CONFLICT (day) DO NOTHING RETURNING day', (day, text, '')).fetchone()
    if claimed is None and not resend:
        return None
    channels = []
    DIGEST_DIR.mkdir(parents=True, exist_ok=True)
    (DIGEST_DIR / (day.isoformat() + '.txt')).write_text(text + '\n')
    channels.append('file')
    subject = text.split('\n')[0]
    for channel, send in (('email', lambda: send_email(text, subject)), ('webhook', lambda: send_webhook(text))):
        try:
            if send():
                channels.append(channel)
        except (OSError, smtplib.SMTPException, httpx.HTTPError, KeyError) as error:
            # A failed channel is logged; the file copy is always there
            logger.warning('Digest %s via %s failed: %s', day, channel, error)
    with conn.transaction():
        conn.execute('UPDATE digests SET body = %s, channels = %s, created_at = now() WHERE day = %s',
                     (text, ','.join(channels), day))
    logger.info('Digest for %s sent via %s', day, ', '.join(channels))
    return channels


def maybe_send(conn, cfg):
    """Purpose: called by the alert loop every minute; sends yesterday's digest once, after the local send time.
    Assumption: "now" is the tools' clock (newest reading in demo mode, wall clock in production), so this
                check and the tools agree on which day is yesterday."""
    clock = ToolContext(cfg, conn).data['clock']
    if clock is None:
        return None                                 # no data yet
    send_after = datetime.time.fromisoformat(cfg.settings['digest']['send_after_local'])
    if clock.astimezone(cfg.tz).time() < send_after:
        return None
    found = conn.execute('SELECT 1 FROM digests WHERE day = %s',
                         (local_day(clock, cfg.tz) - datetime.timedelta(days=1),)).fetchone()
    if found is not None:
        return None
    day, text = build_digest(conn, cfg)
    return deliver(conn, day, text)


if __name__ == "__main__":
    # Demo: print the digest for the newest data (nothing is stored or sent)
    from services.shared import db
    from services.shared.config import get_config
    demo_conn = db.connect('writer')
    print(build_digest(demo_conn, get_config())[1])
    demo_conn.close()
