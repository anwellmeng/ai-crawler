"""Entry point for PyInstaller: it needs a script, not a module run with -m."""
from author_crawler.app import main

raise SystemExit(main())
