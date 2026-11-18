"""Double-click entry point for Windows (uses pythonw, no console)."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from plugbeacon.gui import main  # noqa: E402

sys.exit(main())
