"""One update with TriB from a scheduler (optional): python sync_trib.py"""
import sys

from app import app
import trib

with app.app_context():
    if not trib.is_on():
        sys.exit("The TriB link is switched off.")
    try:
        print(trib.sync())
    except trib.TribError as e:
        sys.exit(str(e))
