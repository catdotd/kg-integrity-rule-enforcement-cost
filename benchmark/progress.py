"""Display progress immediately and retain a log for each workflow or benchmark run."""
import logging
import sys
from pathlib import Path

logger = logging.getLogger('benchmark')


def configure_logging(path):
    """Send the same messages to the terminal and a persistent log file."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        handler.close()
    logger.setLevel(logging.INFO)
    logger.propagate = False
    formatter = logging.Formatter('%(asctime)s [%(levelname)s] %(message)s', datefmt='%Y-%m-%d %H:%M:%S')
    for handler in (logging.StreamHandler(sys.stdout), logging.FileHandler(path, encoding='utf-8')):
        handler.setFormatter(formatter)
        logger.addHandler(handler)
    logger.info('Progress log: %s', path.resolve())
