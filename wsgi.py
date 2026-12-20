"""
OMNITRON WSGI entry point.
The messaging engine is NOT started here.
Run with Gunicorn behind a reverse proxy.
"""

from app import app

application = app
