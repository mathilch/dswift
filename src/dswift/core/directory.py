"""The bank directory: bank ID -> base URL of that bank's service. Off-chain addressing, like a SWIFT
directory. dswift-localnet writes it; bank services and the CLI read it."""
import json
from collections.abc import Mapping
from pathlib import Path

from dswift.core.jsonpath import JsonError, get_object, get_str, load_file


def save_directory(path: Path, directory: Mapping[str, str]) -> None:
    path.write_text(json.dumps(dict(directory), indent=2) + "\n")


def load_directory(path: Path) -> dict[str, str]:
    """Raises JsonError if the file isn't a JSON object of bank ID -> URL strings."""
    data = load_file(path)
    try:
        return {bank_id: get_str(data, bank_id) for bank_id in get_object(data)}
    except JsonError as e:
        raise JsonError(f"{path}: {e}") from e
