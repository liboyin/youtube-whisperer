"""The coordinator's real entry point with short pauses, for `test_end_to_end.py`.

Only the pause between two rounds and the time between two searches differ from production. The network guard
covers the whole process.
"""

import network_guard

import youtube_whisperer.__main__ as entrypoint
from youtube_whisperer import workflow

POLL_SECONDS = 0.02
SEARCH_SECONDS = 0.3

if __name__ == '__main__':
    network_guard.guard_process()
    workflow.Workflow.__init__.__kwdefaults__['poll_seconds'] = POLL_SECONDS
    workflow.SEARCH_SECONDS = SEARCH_SECONDS
    entrypoint.cli()
