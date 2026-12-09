# Morning digest: a day is delivered once (a restart or a second loop never sends it twice); --resend sends again
import datetime

from services.ingest import digest

DAY = datetime.date(2026, 11, 20)


def test_a_day_is_delivered_once_unless_resend(test_db, tmp_path, monkeypatch):
    monkeypatch.setattr(digest, 'DIGEST_DIR', tmp_path)
    monkeypatch.delenv('SMTP_HOST', raising=False)
    monkeypatch.delenv('DIGEST_WEBHOOK_URL', raising=False)
    assert digest.deliver(test_db, DAY, 'report one') == ['file']
    assert digest.deliver(test_db, DAY, 'report two') is None                 # already sent
    assert (tmp_path / '2026-11-20.txt').read_text() == 'report one\n'
    assert digest.deliver(test_db, DAY, 'report two', resend=True) == ['file']
    row = test_db.execute('SELECT body, channels FROM digests WHERE day = %s', (DAY,)).fetchone()
    assert row == {'body': 'report two', 'channels': 'file'}


def test_digest_says_so_when_yesterday_has_no_readings(cfg, test_db):
    # A plant total of 0 kWh has no idle share: the digest crashed and took the alert loop with it
    from services.ingest import store
    from tests.conftest import reading
    for day in (20, 22):                     # readings on the 20th and 22nd: the 21st ("yesterday") is empty
        row = reading(0, ts=datetime.datetime(2026, 11, day, 6, 0, tzinfo=datetime.UTC))
        row['ts'] = row['ts'].isoformat()
        row.pop('qflags')
        store.save_batch(test_db, cfg, 'chiller', [row], datetime.datetime(2026, 11, day, 6, 1, tzinfo=datetime.UTC))
    _, text = digest.build_digest(test_db, cfg)
    assert 'no readings were received' in text
