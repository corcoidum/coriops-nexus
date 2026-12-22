"""호스트와 앱에서 같은 규칙으로 출력 경로를 확인한다."""

from collections.abc import Iterable
from pathlib import Path
import stat
import unicodedata


def _compact(name: str) -> str:
    return "".join(unicodedata.normalize("NFKC", name).casefold().split())


def local_directory(folder: Path, forbidden: Iterable[str]) -> Path:
    if (not folder.is_absolute() or folder == folder.parent or ".." in folder.parts
            or str(folder).startswith(("//", "\\\\")) or "$" in str(folder)):
        raise ValueError("INVALID_EXPORT_DIRECTORY")
    names = [_compact(name) for name in forbidden]
    for path in (*reversed(folder.parents), folder):
        if any(name in _compact(path.name) for name in names):
            raise ValueError("SYNC_DIRECTORY")
        info = path.lstat()
        if (not stat.S_ISDIR(info.st_mode)
                or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            raise ValueError("LINK_OR_NON_DIRECTORY")
    if folder.resolve(strict=True) != folder:
        raise ValueError("PATH_CHANGED")
    return folder


def inside_directory(folder: Path, protected: Path) -> bool:
    """검사한 실제 폴더와 모든 상위 폴더를 대조한다. 대소문자 별칭도 같은 객체다."""
    try:
        return any(candidate.samefile(protected) for candidate in (folder, *folder.parents))
    except OSError as error:
        raise ValueError("DIRECTORY_IDENTITY_UNKNOWN") from error
