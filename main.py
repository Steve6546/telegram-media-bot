"""Process entry point for container hosts (BotKeep / Render / Fly.io / VPS).

``pip install -r requirements.txt`` + ``python main.py`` is enough: the
package lives under ``src/`` and is put on ``sys.path`` here, so no editable
install is required on a hosting panel.
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from mediabot.__main__ import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
