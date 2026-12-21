"""Recent log lines kept in memory for the owner panel, with secrets removed."""
import logging
import re
from collections import deque

SECRETS = re.compile(r"\d{6,12}:[A-Za-z0-9_-]{30,}|[A-Za-z0-9_\-+/=]{80,}|\b[0-9a-f]{32}\b")


class LogBuffer(logging.Handler):
    def __init__(self):
        super().__init__(logging.INFO)
        self.lines: deque[str] = deque(maxlen=200)
        self.errors: deque[str] = deque(maxlen=50)
        self.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s", "%H:%M:%S"))

    def emit(self, record: logging.LogRecord) -> None:
        try:
            line = SECRETS.sub("[hidden]", self.format(record))[:2000]
        except Exception:
            return
        self.lines.append(line)
        if record.levelno >= logging.WARNING:
            self.errors.append(line)
