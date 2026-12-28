class SsoError(Exception):
    """A sign-in that is refused. `code` goes to the browser; `message` is for the people who manage the connection."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code, self.message = code, message
