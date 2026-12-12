"""Root pytest configuration.

Puts the kit root on ``sys.path`` so ``import fsm``, ``import money``, ``import machines``
and ``from app...`` all resolve when pytest is invoked from any working directory.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
