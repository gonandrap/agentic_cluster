# cluster hook protocol 1
"""The judgment seam: who answers a question the cluster could not answer itself

The chain is worker -> lead -> client (design 3.8). At the client a `Judge` decides: answer it
now, or put it to the user. v0 ships only `AskUser` (code, no model): the spec leaves an
answering model to v1 (design 8), where it plugs in here behind `judge` in `client.toml`.
Whatever answers, the client records the question, the answer and who gave it.
"""

from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class Question:
    question_id: str
    order_id: str | None
    project: str | None
    text: str


@dataclass(frozen=True)
class Answer:
    text: str
    by: str  # recorded with the answer, e.g. "user" or a judge's name


class Judge(Protocol):
    name: str

    def decide(self, question: Question) -> Answer | None:
        """An answer to give now, or None to put the question to the user"""
        ...


class AskUser:
    """The default: every question goes to the user"""

    name = "user"

    def decide(self, question: Question) -> Answer | None:
        return None


def make(name: str) -> Judge:
    if name == "user":
        return AskUser()
    raise ValueError(f"unknown judge {name!r}")

#: This module's last line: a copy cut short (an upgrade replacing the package) lacks it,
#: and the PreToolUse hook then allows nothing (`hook.complete`)
END_OF_MODULE = True
