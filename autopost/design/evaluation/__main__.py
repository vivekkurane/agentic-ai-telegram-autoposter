import sys

from .cli import main

sys.exit(main(check_loaded_modules=True))
