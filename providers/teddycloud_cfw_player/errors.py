"""Errors of the TeddyCloud CFW player provider."""

from __future__ import annotations


class TeddyCloudApiError(Exception):
    """A request to the TeddyCloud API was answered with an error status."""

    def __init__(self, status: int, message: str) -> None:
        """
        Initialize the error.

        :param status: The HTTP status of the answer.
        :param message: The text of the answer.
        """
        super().__init__(f"TeddyCloud answered {status}: {message}")
        self.status = status
        self.message = message
