"""
The Signal — DailyAIWire.news
Public newsletter archive routes.
Phase 3: GEO — Automated weekly curation with public archive.
"""
import json
from flask import Blueprint, render_template, abort
from db import get_db_connection
from helpers import format_plaintext_html
from services.newsletter_visibility import public_editions

signal_bp = Blueprint('signal', __name__)


@signal_bp.route('/signal')
def signal_archive():
    """Public archive of past newsletter editions."""
    conn = get_db_connection()
    try:
        newsletters = conn.execute('''
            SELECT n.id, n.subject, n.intro_text, n.scheduled_date, n.status,
                   n.article_ids,
                   (SELECT COUNT(*) FROM newsletter_deliveries WHERE newsletter_id = n.id) as sent_count
            FROM newsletters n
            WHERE n.status = 'SENT'
            ORDER BY n.scheduled_date DESC
            LIMIT 50
        ''').fetchall()
    except Exception:
        newsletters = []
    editions = public_editions(conn, newsletters)
    conn.close()

    for edition in editions:
        # Truncate intro for the archive card
        intro = edition['intro_text']
        edition['intro_preview'] = intro[:200] + '...' if len(intro) > 200 else intro

    return render_template('signal.html', editions=editions)


@signal_bp.route('/signal/<int:newsletter_id>')
def signal_detail(newsletter_id):
    """Individual newsletter web view — readable version of emailed content."""
    conn = get_db_connection()
    try:
        nl = conn.execute('SELECT * FROM newsletters WHERE id = ? AND status = ?',
                          (newsletter_id, 'SENT')).fetchone()
    except Exception:
        nl = None

    if not nl:
        conn.close()
        abort(404)

    nl_dict = public_editions(conn, [nl], include_articles=True)[0]

    # Parse article metadata (per-article blurbs)
    article_metadata = {}
    try:
        article_metadata = json.loads(nl_dict.get('article_metadata') or '{}')
    except Exception:
        pass

    conn.close()

    newsletter_intro_html = format_plaintext_html(nl_dict.get('intro_text', ''))

    return render_template('signal_detail.html',
                           newsletter=nl_dict,
                           articles=nl_dict['articles'],
                           article_metadata=article_metadata,
                           newsletter_intro_html=newsletter_intro_html)
