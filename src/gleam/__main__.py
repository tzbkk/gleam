import sys

from gleam.router import dispatch


def _reconfigure_streams() -> None:
    """Pin stdout/stderr to UTF-8 with LF-only line endings.

    Byte determinism for ``--json`` output and no encoding errors in
    human output: both streams otherwise follow the locale encoding,
    so a non-UTF-8 locale would change the bytes a run emits. Skipped
    when a stream lacks ``reconfigure`` (e.g. a replaced/None stream
    under an embedding host).
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(encoding="utf-8", newline="\n")


if __name__ == "__main__":
    _reconfigure_streams()
    sys.exit(dispatch(sys.argv[1:]))
