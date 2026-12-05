import sys
from pathlib import Path

# the panel modules are plain files in tools/panel, not an installed package
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
