import logging
import re
from pathlib import Path
from threading import Lock


def parse_keys(value, name):
    if isinstance(value, str):
        value = re.split(r"[\s,]+", value.strip())
    if (
        not isinstance(value, list)
        or not value
        or not all(
            isinstance(k, str)
            and re.fullmatch(r"[^,\s]+", k.strip())
            and k.isascii()
            and k.strip().isprintable()
            for k in value
        )
    ):
        raise ValueError(f"{name} requires a nonempty string or list of keys")
    return list(dict.fromkeys(k.strip() for k in value))


def read_key_file(filename, name):
    """Read a host-only snapshot when starting a run. Never echo key material."""
    path = Path(filename).expanduser()
    if not path.is_file():
        raise ValueError(f"{name} requires a readable file: {path}")
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except (OSError, UnicodeError) as exc:
        raise ValueError(f"Cannot read {name} as UTF-8: {path}") from exc
    keys = [line.strip() for line in lines if line.strip() and not line.lstrip().startswith("#")]
    try:
        return parse_keys(keys, name)
    except ValueError as exc:
        raise ValueError(f"{name} requires at least one key, one per line: {path}") from exc


class KeyPool:
    """Retire a key once, even if several requests failed concurrently."""

    def __init__(self, output, provider, keys):
        self.provider = provider
        self.keys = keys
        self.state = output / f".{provider}-index"
        self.index = int(self.state.read_text()) if self.state.exists() else 0
        if not 0 <= self.index <= len(keys):
            raise ValueError(f"Invalid saved {provider} key index")
        self.lock = Lock()

    def current(self):
        with self.lock:
            return (
                (self.index, self.keys[self.index])
                if self.index < len(self.keys)
                else (self.index, None)
            )

    def retire(self, index, reason):
        with self.lock:
            if index != self.index:
                return False
            tmp = self.state.with_suffix(".tmp")
            tmp.write_text(str(index + 1))
            tmp.replace(self.state)
            self.index += 1
            logging.getLogger(__name__).warning(
                "%s key %d/%d disabled (%s)", self.provider, self.index, len(self.keys), reason
            )
            return self.index < len(self.keys)
