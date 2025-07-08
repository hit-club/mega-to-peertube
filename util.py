import os
from pathlib import PureWindowsPath

def to_relative_posix_path(path: str) -> str:
    return f'./{PureWindowsPath(os.path.normpath(path)).as_posix()}'