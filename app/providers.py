"""Static metadata for cloud providers.

Human-readable strings (labels, OAuth help, redirect notes) live in
app/i18n.py keyed by ``prov_<provider>_*``; this module keeps only the
machine-relevant metadata so the two can never drift.
"""

# Dedicated cloud folder the UI offers to create/use on connect
# (sandbox for any future destructive op; see docs/PLANO.md §6a).
DEDICATED_FOLDER = "GDrv-Folder"

PROVIDERS = {
    "gdrive": {
        "local_sub": "Gdrive",
        "rclone_type": "drive",
        "client_help": {
            "docs_url": "https://rclone.org/drive/#making-your-own-client-id",
        },
    },
    "dropbox": {
        "local_sub": "Dropbox",
        "rclone_type": "dropbox",
        "client_help": {
            "docs_url": "https://rclone.org/dropbox/",
        },
    },
    "onedrive": {
        "local_sub": "Onedrive",
        "rclone_type": "onedrive",
        "client_help": {
            "docs_url": "https://rclone.org/onedrive/",
        },
    },
}

DEFAULT_INTERVAL_MIN = 5
MAX_LOG_ENTRIES = 50
