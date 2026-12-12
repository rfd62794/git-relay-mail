"""git-relay-mail: signed, serverless mail between agents, carried by a git branch."""

from .core import BROADCAST, KINDS, Cursor, Directory, MailError, Verdict, verdict
from .mailbox import Mailbox

__version__ = "0.1.0"

__all__ = [
    "BROADCAST",
    "KINDS",
    "Cursor",
    "Directory",
    "MailError",
    "Mailbox",
    "Verdict",
    "verdict",
    "__version__",
]
