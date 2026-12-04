"""Operator pause for new mail-producing HTTP requests, not background workers."""
from functools import wraps
from pathlib import Path

from flask import current_app, request


def require_mail_admission(view):
    @wraps(view)
    def guarded(*args, **kwargs):
        if request.method == "POST":
            try:
                (Path.home() / ".dailyaiwire-mail-paused").lstat()
            except FileNotFoundError:
                pass
            except OSError:
                current_app.logger.exception("Cannot check mail pause; refusing new mail")
                return _paused_response()
            else:
                return _paused_response()
        return view(*args, **kwargs)

    return guarded


def _paused_response():
    return ("Email requests are temporarily paused. Please try again in one minute.", 503,
            {"Retry-After": "60", "Cache-Control": "no-store", "Content-Type": "text/plain; charset=utf-8"})
