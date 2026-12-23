"""The packaged runner the desktop app starts: `scraper0 agent …`, without the server's code (see engine.spec)."""
import multiprocessing
import sys

if __name__ == "__main__":
    multiprocessing.freeze_support()
    from scraper0.agent.cli import main
    sys.exit(main(sys.argv[1:], configure_logging=True))
