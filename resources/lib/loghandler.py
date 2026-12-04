#!/usr/bin/env python
# -*- coding: utf-8 -*-
import logging
import xbmc
###############################################################################
LEVELS = {
    logging.ERROR: xbmc.LOGERROR,
    logging.WARNING: xbmc.LOGWARNING,
    logging.INFO: xbmc.LOGINFO,
    logging.DEBUG: xbmc.LOGDEBUG
}
###############################################################################


# Marks PKC's handler. reuselanguageinvoker keeps the 'PLEX' logger alive
# between plugin calls while this module (and LogHandler) is loaded again, so
# an isinstance() check would miss the handler of the previous call
HANDLER_MARKER = '_pkc_kodi_log_handler'


def config():
    """
    Attaches exactly one Kodi log handler to the 'PLEX' logger, also if
    called again in the same Python interpreter
    """
    logger = logging.getLogger('PLEX')
    for handler in list(logger.handlers):
        if getattr(handler, HANDLER_MARKER, False):
            logger.removeHandler(handler)
    logger.addHandler(LogHandler())
    logger.setLevel(logging.DEBUG)


class LogHandler(logging.StreamHandler):
    def __init__(self):
        logging.StreamHandler.__init__(self)
        setattr(self, HANDLER_MARKER, True)
        self.setFormatter(logging.Formatter(fmt='%(name)s: %(message)s'))

    def emit(self, record):
        xbmc.log(self.format(record), level=LEVELS[record.levelno])
