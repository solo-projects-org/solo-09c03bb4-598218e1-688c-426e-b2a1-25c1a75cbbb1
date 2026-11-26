"""WSGI entry point.

Kept separate from ``road_ingest.app`` so importing the application factory
(e.g. in tests) does not create a database or secret-key file as a side
effect.
"""

from .app import create_app

app = create_app()
