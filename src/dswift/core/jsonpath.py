"""Typed access to decoded JSON. json.loads returns `object`; these getters return the expected type
or raise JsonError naming the path, so callers need no isinstance checks of their own."""
import json
from pathlib import Path
from typing import cast


class JsonError(ValueError):
    """JSON (a file, an RPC response, a request) that doesn't have the expected shape."""


def get(data: object, *path: str) -> object:
    """The value at `path` (keys of nested objects), or None if any step is missing."""
    for key in path:
        if not isinstance(data, dict):
            return None
        data = cast(dict[str, object], data).get(key)
    return data


def _typed[T](data: object, path: tuple[str, ...], kind: type[T]) -> T:
    """The value at `path` if it has type `kind` (a bool doesn't count as an int); else JsonError."""
    value = get(data, *path)
    if not isinstance(value, kind) or (kind is int and isinstance(value, bool)):
        raise JsonError(f"{'.'.join(path) or 'value'}: expected {kind.__name__}, got {type(value).__name__}")
    return value


def get_str(data: object, *path: str) -> str:
    return _typed(data, path, str)


def get_int(data: object, *path: str) -> int:
    return _typed(data, path, int)


def get_bool(data: object, *path: str) -> bool:
    return _typed(data, path, bool)


def get_list(data: object, *path: str) -> list[object]:
    return cast(list[object], _typed(data, path, list))


def get_object(data: object, *path: str) -> dict[str, object]:
    return cast(dict[str, object], _typed(data, path, dict))


def get_hex(data: object, *path: str) -> bytes:
    """A hex string, decoded."""
    text = get_str(data, *path)
    try:
        return bytes.fromhex(text)
    except ValueError as e:
        raise JsonError(f"{'.'.join(path)}: expected hex") from e


def load_file(path: Path) -> object:
    """Parse a JSON file. Raises JsonError (naming the file) if it isn't valid JSON."""
    try:
        data: object = json.loads(path.read_text())
    except json.JSONDecodeError as e:
        raise JsonError(f"{path}: {e}") from e
    return data
