"""Materialize only the declared files, then check the actual bytes and paths in the recipient's directory."""
import hashlib
import os
from pathlib import Path, PurePosixPath
import tempfile


def digest(data):
    return hashlib.sha256(data).hexdigest()


def checked_name(name):
    if not isinstance(name, str) or not name or '\\' in name or '\x00' in name:
        raise ValueError(f"invalid input name: {name!r}")
    rel = PurePosixPath(name)
    if rel.is_absolute() or str(rel) != name or any(part in ('.', '..') for part in rel.parts) or not rel.parts:
        raise ValueError(f"invalid input name: {name!r}")
    return rel


def physical_subdir(parent, name):
    path = parent / name
    if parent.is_symlink() or path.is_symlink():
        raise ValueError(f"expected a physical task directory: {path}")
    path.mkdir(exist_ok=True)
    return path


def immutable(path, contents):
    """Install complete bytes once, tolerating a concurrent identical creator."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists() and not path.is_symlink():
        with tempfile.NamedTemporaryFile(dir=path.parent) as temp:
            temp.write(contents)
            temp.flush()
            try:
                os.link(temp.name, path)
            except FileExistsError:
                pass
    if path.is_symlink() or not path.is_file() or path.read_bytes() != contents:
        raise ValueError(f"existing bytes differ: {path}")


def tree_files(root):
    if root.is_symlink() or not root.is_dir():
        raise ValueError(f"expected real directory: {root}")
    files = {}
    for path in root.rglob('*'):
        if path.is_symlink() or not (path.is_dir() or path.is_file()):
            raise ValueError(f"unexpected input entry: {path}")
        if path.is_file():
            name = path.relative_to(root).as_posix()
            checked_name(name)
            files[name] = path.read_bytes()
    return files


def install_inputs(folder, expected):
    # A pre-existing extra file or a changed byte stops the next native action.
    folder.mkdir(parents=True, exist_ok=True)
    present = tree_files(folder)
    unexpected = set(present) - set(expected)
    if unexpected:
        raise ValueError(f"unexpected input files: {sorted(unexpected)}")
    for name, data in expected.items():
        immutable(folder / checked_name(name), data)
    if tree_files(folder) != expected:
        raise ValueError("recipient projection changed before dispatch")
    return {k: digest(v) for k, v in expected.items()}
