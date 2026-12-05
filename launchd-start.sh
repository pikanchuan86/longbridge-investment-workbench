#!/bin/sh
# Start HTTP immediately; the server refreshes data in the background.
cd "$(dirname "$0")"
# OpenD is recovered explicitly from the dashboard. Do not reopen an app that
# may have been intentionally closed whenever the web service restarts.
exec python3 app/server.py
