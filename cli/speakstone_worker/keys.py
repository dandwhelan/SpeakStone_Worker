"""Single key presses without Enter, on Windows (msvcrt) and POSIX (termios)."""
import os
import sys
import time

ESC = 0x1b


def key_from(data):
    """One key from the bytes one key press sent to a POSIX terminal. -> lower-case character, "\x1b" for the Esc key,
    or None. An arrow or function key sends ESC and more bytes ("\x1b[A" for up): that is no key. Until 2026-12-12 those
    bytes were read one at a time, so Up was Esc and then "[" and "a", and Right ("\x1b[C") reached a screen as "c"."""
    if not data:
        return None
    if data[0] == ESC:
        return "\x1b" if len(data) == 1 else None
    text = data.decode("utf-8", errors="ignore")
    return text[0].lower() if text else None


def drain():
    """Throw away keys already pressed, so one that was meant for the screen being left does not act on the next."""
    try:
        if sys.platform == "win32":
            import msvcrt
            while msvcrt.kbhit():
                msvcrt.getwch()
        elif sys.stdin.isatty():
            import termios
            termios.tcflush(sys.stdin.fileno(), termios.TCIFLUSH)
    except Exception:
        pass


class KeyReader:
    def __init__(self):
        self._old = None

    def __enter__(self):
        if sys.platform != "win32" and sys.stdin.isatty():
            import termios
            import tty
            self._fd = sys.stdin.fileno()
            self._old = termios.tcgetattr(self._fd)
            tty.setcbreak(self._fd)
        return self

    def __exit__(self, *a):
        if self._old is not None:
            import termios
            termios.tcsetattr(self._fd, termios.TCSADRAIN, self._old)

    def poll(self, timeout=0.25):
        """Return one lower-case character, or None when nothing was pressed within `timeout` seconds."""
        if sys.platform == "win32":
            import msvcrt
            end = time.time() + timeout
            while True:
                if msvcrt.kbhit():
                    ch = msvcrt.getwch()
                    if ch in ("\x00", "\xe0"):
                        msvcrt.getwch()
                        return None
                    if ch == "\x03":
                        raise KeyboardInterrupt
                    return ch.lower()
                if time.time() >= end:
                    return None
                time.sleep(0.02)
        if not sys.stdin.isatty():
            time.sleep(timeout)
            return None
        import select
        # The terminal's own bytes (os.read), not sys.stdin.read(1): that kept the rest of an arrow key in Python's
        # buffer, where select() cannot see it, so the leftover letters arrived with the next key press instead.
        fd = sys.stdin.fileno()
        if not select.select([fd], [], [], timeout)[0]:
            return None
        data = os.read(fd, 64)
        if not data:                                  # the terminal went away: do not spin
            time.sleep(timeout)
            return None
        if data == bytes([ESC]) and select.select([fd], [], [], 0.05)[0]:
            data += os.read(fd, 64)                   # the rest of an escape sequence that came in two reads
        return key_from(data)

    def wait(self):
        while True:
            k = self.poll(0.5)
            if k:
                return k
