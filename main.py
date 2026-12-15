"""Entry point for NetStats desktop app and --uninstall handler."""

import sys

if "--uninstall" in sys.argv[1:]:
    from netstats.uninstaller import main as _run
else:
    from netstats.app import main as _run

if __name__ == "__main__":
    _run()
