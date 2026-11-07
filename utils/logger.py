import logging
import sys

LOG_FORMAT = "%(asctime)s  [%(levelname)-8s]  %(name)s: %(message)s"
LOG_DATE   = "%Y-%m-%d %H:%M:%S"


def setup(level: int = logging.INFO) -> None:
    """Call once at startup (in main.py) before anything else logs."""
    logging.basicConfig(
        level=level,
        format=LOG_FORMAT,
        datefmt=LOG_DATE,
        handlers=[
            logging.StreamHandler(sys.stdout),
            logging.FileHandler("bot.log", encoding="utf-8"),
        ],
    )
    # Quieten noisy third-party loggers
    logging.getLogger("discord").setLevel(logging.WARNING)
    logging.getLogger("discord.http").setLevel(logging.WARNING)
    logging.getLogger("aiohttp").setLevel(logging.WARNING)


def get(name: str) -> logging.Logger:
    """Shorthand for logging.getLogger — use in every file."""
    return logging.getLogger(name)