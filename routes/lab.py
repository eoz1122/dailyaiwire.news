"""
Lab routes — DailyAIWire.news
Lab/editorial blog index and single post pages.
"""
from flask import Blueprint, render_template, abort

from db import get_db_connection
from lab_posts import get_lab_post as get_lab_post_from_file
from services.editorials import (
    PUBLIC_BLOG_POST,
    get_combined_lab_posts,
    normalize_editorial_post,
)

lab_bp = Blueprint('lab', __name__)

@lab_bp.route('/lab')
def lab_index():
    posts = get_combined_lab_posts(published_only=True)
    return render_template('lab_index.html', posts=posts)


@lab_bp.route('/lab/<slug>')
def lab_post(slug):
    post = get_lab_post_from_file(slug)

    # If not in file, check DB
    if not post:
        conn = get_db_connection()
        try:
            row = conn.execute(
                f'SELECT * FROM blog_posts WHERE slug = ? AND {PUBLIC_BLOG_POST}', (slug,)
            ).fetchone()
            if row:
                post = normalize_editorial_post(dict(row))
        except Exception:
            pass
        conn.close()

    if not post:
        abort(404)

    post = normalize_editorial_post(post)

    return render_template('lab_post.html', post=post)
