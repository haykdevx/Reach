"""Lets `python -m reach` work like the `reach` command."""
import sys

from .cli import main

sys.exit(main())
