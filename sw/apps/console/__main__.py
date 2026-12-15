"""`python -m sw.apps.console`: the console's web server (see server.py)."""

import sys

from .server import main

sys.exit(main())
