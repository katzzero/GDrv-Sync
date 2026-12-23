"""Isolate the app from the real /data and /sync before any app import.

rclone_ops/scheduler read the environment at import time, so this must run
before the first test module imports the app.
"""
import os
import tempfile

_TMP = tempfile.mkdtemp(prefix="gdrv-test-")
os.environ["DATA_DIR"] = os.path.join(_TMP, "data")
os.environ["SYNC_DIR"] = os.path.join(_TMP, "sync")
