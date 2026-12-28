#!/bin/sh
# Container entry point (BotKeep free tier: 512 MB RAM / 50% CPU / 1 GB disk).
#
# Runs the bot under the Rust warden (process-tree memory guard + crash
# supervision with backoff) when the Linux binary is present, otherwise runs
# Python directly. Override the limits with WARDEN_SOFT_MB / WARDEN_HARD_MB.
set -eu

DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
cd "$DIR"

# Make bundled tools (static ffmpeg/ffprobe if provided) visible on PATH.
if [ -d "$DIR/bin" ]; then
  case ":$PATH:" in
    *":$DIR/bin:"*) ;;
    *) PATH="$DIR/bin:$PATH"; export PATH ;;
  esac
fi

PY=$(command -v python3 || command -v python || true)
if [ -z "$PY" ]; then
  echo "start.sh: python interpreter not found" >&2
  exit 127
fi

WARDEN=""
for candidate in "$DIR/bin/mediabot-warden-linux-x64" "$DIR/bin/mediabot-warden"; do
  if [ -f "$candidate" ]; then
    if [ ! -x "$candidate" ]; then
      chmod +x "$candidate" 2>/dev/null || true
    fi
    if [ -x "$candidate" ]; then
      WARDEN="$candidate"
      break
    fi
  fi
done

if [ -n "$WARDEN" ] && [ "${MEDIABOT_WARDEN:-1}" != "0" ]; then
  echo "start.sh: launching under warden ($WARDEN)"
  exec "$WARDEN" \
    --soft-mb "${WARDEN_SOFT_MB:-360}" \
    --hard-mb "${WARDEN_HARD_MB:-450}" \
    --poll-ms "${WARDEN_POLL_MS:-1000}" \
    -- "$PY" "$DIR/main.py"
fi
if [ "${MEDIABOT_WARDEN:-1}" != "0" ]; then
  echo "start.sh: warden binary unavailable; running python directly" >&2
fi
exec "$PY" "$DIR/main.py"
