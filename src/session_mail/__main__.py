"""Allow running via `python -m session_mail`."""
import sys
from session_mail.cli import main

if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
