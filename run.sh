#!/bin/sh
# Start the bot. The first run installs everything and asks for the token.
cd "$(dirname "$0")" || exit 1
exec python3 launch.py
