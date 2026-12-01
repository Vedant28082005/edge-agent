"""The node side of contracts/mqtt.md is NOT re-implemented here: it is the sim-esp32 engine (tools/sim-esp32/simesp32), which
already does the connect lifecycle, retained announce, LWT, cmd dedup and ack, and validates every outgoing payload against
contracts/*.schema.json. On a node it is copied next to this package (deploy/vlmpi/install.sh); in the repo it is found
under tools/."""
from __future__ import annotations

import sys
from pathlib import Path

try:
    import simesp32  # noqa: F401  (installed next to this package)
except ImportError:
    sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "tools" / "sim-esp32"))

from simesp32.clock import Clock  # noqa: E402
from simesp32.config import ConfigError, _node  # noqa: E402
from simesp32.creds import CredError, credentials_for  # noqa: E402
from simesp32.node import PREFIX, Node  # noqa: E402
from simesp32.schemas import Validator  # noqa: E402
from simesp32.transport import MemoryBus, MemoryTransport, PahoTransport  # noqa: E402

__all__ = ["Clock", "ConfigError", "_node", "CredError", "credentials_for", "PREFIX", "Node", "Validator", "MemoryBus",
           "MemoryTransport", "PahoTransport"]
