"""Exceptions raised by tape and catalog operations."""


class JellyTapeError(Exception):
    """Base error for expected JellyTape failures."""


class NoTapeAvailable(JellyTapeError):
    """No in-library cartridge can accept the file or serve the restore."""


class FileTooLarge(JellyTapeError):
    """The file is larger than a single cartridge minus the safety buffer."""


class ChecksumMismatch(JellyTapeError):
    """A written or restored file did not match its SHA-256."""


class TapeNotInLibrary(JellyTapeError):
    """The requested barcode is not currently in the library."""


class TapeNotInserted(JellyTapeError):
    """A standalone drive is waiting for the operator to insert this cartridge."""

    def __init__(self, barcode: str):
        self.barcode = barcode
        super().__init__(f"insert tape {barcode}")


class DriveError(JellyTapeError):
    """A changer or LTFS command failed."""
