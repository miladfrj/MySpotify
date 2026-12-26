class ArchiveError(Exception):
    """A message safe to display to the operator."""


class SpotifyError(ArchiveError):
    def __init__(self, status: int, endpoint: str, detail: str):
        self.status = status
        super().__init__(f"خطای اسپاتیفای در {endpoint} ({status})\n{detail}")


class UncertainDelivery(ArchiveError):
    pass
