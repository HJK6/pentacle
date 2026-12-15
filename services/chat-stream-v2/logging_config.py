"""UTC diagnostics for the daemon and satellite's existing stderr sink."""
import logging
import time


class UTCFormatter(logging.Formatter):
    converter = time.gmtime


#: At DEBUG the websockets library logs the head and tail of every frame it receives, which for a
#: `secret.put` is part of the value. The daemon never lets these loggers below INFO.
WEBSOCKETS_LOGGERS = ("websockets", "websockets.server", "websockets.protocol", "websockets.client")


def pin_websockets_loggers() -> None:
    for name in WEBSOCKETS_LOGGERS:
        logger = logging.getLogger(name)
        if logger.level < logging.INFO:  # includes NOTSET, which would follow the root logger
            logger.setLevel(logging.INFO)


pin_websockets_loggers()


def configure_logging(level: int | str, *, daemon: bool = False) -> None:
    pin_websockets_loggers()
    if logging.getLogger().handlers:
        return
    if daemon:
        from managed_logs import install
        install()
    handler = logging.StreamHandler()
    handler.setFormatter(UTCFormatter(
        "%(asctime)s.%(msecs)03dZ %(levelname)s %(name)s %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S",
    ))
    # basicConfig remains a no-op when an embedding caller owns the handlers.
    logging.basicConfig(level=level, handlers=[handler])
