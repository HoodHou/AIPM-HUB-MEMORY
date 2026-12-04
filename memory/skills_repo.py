"""Agent Skills filesystem repository: compatible with AIPM-HUB 12-char SHA-256 digests and atomic writes."""

import difflib
import hashlib
import os
import re
import shutil
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import uuid4

from memory.auth import Refused

ENTRY = "SKILL.md"
MAX_FILE = 512 * 1024
DEVICE = re.compile(r"(con|prn|aux|nul|com[1-9]|lpt[1-9])", re.I)
SKILL_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")


@dataclass(frozen=True)
class DiskSkill:
    name: str
    description: str
    tags: tuple[str, ...]
    files: tuple[str, ...]
    version: str
    entry_lines: int


def library_dir() -> Path:
    raw = os.environ.get("AIPM_MEMORY_SKILLS_DIR", "").strip()
    if raw:
        return Path(raw).resolve()
    return (Path(__file__).resolve().parent.parent / "skills").resolve()


def publish_dir() -> Path | None:
    raw = os.environ.get("AIPM_MEMORY_PUBLISH_DIR", "").strip()
    return Path(raw).resolve() if raw else None


def version_of(payload: bytes) -> str:
    """Short SHA-256 content fingerprint, identical to AIPM-HUB's skill versioning."""
    return hashlib.sha256(payload).hexdigest()[:12]


def version_of_text(text: str) -> str:
    return version_of(text.encode("utf-8"))


def parse_front_matter(text: str) -> dict[str, str]:
    if not text.startswith("---"):
        return {}
    head, closed, _ = text[3:].partition("\n---")
    if not closed:
        return {}
    fields: dict[str, str] = {}
    for line in head.splitlines():
        key, colon, value = line.partition(":")
        if colon and key and key == key.strip() and not key.startswith("#"):
            fields[key] = value.strip().strip("\"'")
    return fields


def parse_tags(raw: str) -> tuple[str, ...]:
    return tuple(tag for tag in re.split(r"[\s,，、\[\]]+", raw or "") if tag)


def validate_skill_name(name: str) -> str:
    cleaned = name.strip()
    if not SKILL_NAME_RE.fullmatch(cleaned) or DEVICE.fullmatch(cleaned):
        raise Refused("技能名称只能包含小写字母、数字、连字符和下划线，且以字母或数字开头（最长 64 字符）", 400)
    return cleaned


def validate_rel_path(rel_path: str) -> str:
    cleaned = rel_path.replace("\\", "/")
    if not cleaned or cleaned.startswith("/") or ".." in cleaned.split("/"):
        raise Refused(f"非法技能文件相对路径：{rel_path}", 400)
    parts = cleaned.split("/")
    if any(not part or part.startswith(".") or ":" in part for part in parts):
        raise Refused(f"技能文件路径不能包含隐藏段或盘符：{rel_path}", 400)
    if any(part.endswith((".", " ")) or DEVICE.fullmatch(part.split(".")[0])
           or re.search(r'[<>"|?*\x00-\x1f]', part) for part in parts):
        raise Refused(f"技能文件路径不兼容 Windows：{rel_path}", 400)
    if cleaned.casefold() == ENTRY.casefold() and cleaned != ENTRY:
        raise Refused("入口文件必须写作 SKILL.md", 400)
    return "/".join(parts)


def _iter_files(folder: Path) -> list[Path]:
    found: list[Path] = []
    for root, directories, files in folder.walk():
        directories[:] = [
            name for name in directories if not name.startswith(".") and not (root / name).is_junction() and not (root / name).is_symlink()
        ]
        for name in files:
            path = root / name
            if not name.startswith(".") and not path.is_symlink() and path.is_file() and path.resolve().is_relative_to(folder):
                found.append(path)
    return sorted(found, key=lambda path: (path != folder / ENTRY, path))


def describe_skill(name: str, *, base_dir: Path | None = None) -> DiskSkill | None:
    root = (base_dir or library_dir()).resolve()
    if not SKILL_NAME_RE.fullmatch(name):
        return None
    folder = root / name
    if not folder.is_dir():
        return None
    try:
        resolved_folder = folder.resolve()
        if resolved_folder != folder:
            return None
        entry_path = (resolved_folder / ENTRY).resolve()
        if not entry_path.is_file() or not entry_path.is_relative_to(resolved_folder):
            return None
        entry_bytes = entry_path.read_bytes()
        entry_text = entry_bytes.decode("utf-8")
        fields = parse_front_matter(entry_text)
        files = _iter_files(resolved_folder)
    except (OSError, RuntimeError, UnicodeDecodeError):
        return None
    names = sorted(
        (path.relative_to(resolved_folder).as_posix() for path in files),
        key=lambda item: (item != ENTRY, item),
    )
    return DiskSkill(
        name=name,
        description=fields.get("description", ""),
        tags=parse_tags(fields.get("tags", "")),
        files=tuple(names),
        version=version_of(entry_bytes),
        entry_lines=len(entry_text.splitlines()),
    )


def list_disk_skills(*, base_dir: Path | None = None) -> list[DiskSkill]:
    root = (base_dir or library_dir()).resolve()
    if not root.is_dir():
        return []
    result: list[DiskSkill] = []
    for folder in sorted(p for p in root.iterdir() if p.is_dir() and not p.name.startswith(".")):
        skill = describe_skill(folder.name, base_dir=root)
        if skill is not None:
            result.append(skill)
    return result


def resolve_digest(skill_name: str, file: str = ENTRY, *, base_dir: Path | None = None) -> str | None:
    root = (base_dir or library_dir()).resolve()
    if not SKILL_NAME_RE.fullmatch(skill_name):
        return None
    try:
        rel = validate_rel_path(file)
    except Refused:
        return None
    folder = (root / skill_name).resolve()
    target = (folder / rel).resolve()
    if not target.is_file() or not target.is_relative_to(folder):
        return None
    try:
        payload = target.read_bytes()
    except OSError:
        return None
    if len(payload) > MAX_FILE:
        return None
    return version_of(payload)


def read_skill_bundle(name: str, *, base_dir: Path | None = None) -> dict[str, dict[str, Any]]:
    """Read every UTF-8 text file in a skill directory into {rel_path: {content, digest, lines}}."""
    name = validate_skill_name(name)
    root = (base_dir or library_dir()).resolve()
    folder = root / name
    if folder.is_symlink() or folder.is_junction():
        raise Refused("技能目录不能是链接", 400)
    if not folder.is_dir():
        return {}
    bundle: dict[str, dict[str, Any]] = {}
    for path in _iter_files(folder):
        rel = path.relative_to(folder).as_posix()
        if path.stat().st_size > MAX_FILE:
            continue
        payload = path.read_bytes()
        if len(payload) > MAX_FILE or b"\x00" in payload:
            continue
        try:
            text = payload.decode("utf-8")
        except UnicodeDecodeError:
            continue
        bundle[rel] = {
            "content": text,
            "digest": version_of(payload),
            "lines": len(text.splitlines()),
        }
    return bundle


def validate_change_paths(folder: Path, paths: list[str], current: dict) -> None:
    """Reject aliases, file/directory conflicts and writes through links."""
    spelling: dict[str, str] = {}
    disk_names: dict[Path, dict[str, str]] = {}
    leaves = {validate_rel_path(rel) for rel in paths}
    if len(leaves) != len(paths):
        raise Refused("同一改动中不能重复指定文件路径", 400)
    for rel in paths:
        clean = validate_rel_path(rel)
        parent = folder
        prefix = ""
        for part in clean.split("/"):
            if prefix in leaves:
                raise Refused(f"技能文件路径冲突：{rel}", 400)
            prefix = f"{prefix}/{part}" if prefix else part
            key = prefix.casefold()
            if spelling.setdefault(key, prefix) != prefix:
                raise Refused(f"技能文件路径大小写冲突：{rel}", 400)
            if parent not in disk_names:
                names = {}
                if parent.is_dir():
                    for child in parent.iterdir():
                        folded = child.name.casefold()
                        names[folded] = child.name if folded not in names else ""
                disk_names[parent] = names
            if disk_names[parent].get(part.casefold(), part) != part:
                raise Refused(f"技能文件路径大小写冲突：{rel}", 400)
            parent = parent / part
            if parent.is_symlink() or parent.is_junction():
                raise Refused(f"技能文件路径不能经过链接：{rel}", 400)
            if prefix != clean and parent.exists() and not parent.is_dir():
                raise Refused(f"技能文件路径冲突：{rel}", 400)
        if parent.exists() and clean not in current:
            raise Refused(f"不能修改非托管文件：{rel}", 400)


def bundle_for_files(files: dict[str, str], current: dict) -> dict[str, dict[str, Any]]:
    """Prepare the exact text and digests that will be written."""
    bundle = {}
    for rel, content in files.items():
        previous = current.get(rel, {}).get("content")
        if content != previous:
            content = content.replace("\r\n", "\n").replace("\r", "\n")
            if previous and "\r\n" in previous:
                content = content.replace("\n", "\r\n")
            elif previous and "\r" in previous:
                content = content.replace("\n", "\r")
        encoded = content.encode("utf-8")
        if len(encoded) > MAX_FILE:
            raise Refused(f"技能文件 {rel} 超过 512 KB 上限", 413)
        if "\x00" in content:
            raise Refused(f"技能文件必须是文本：{rel}", 400)
        bundle[rel] = {"content": content, "digest": version_of(encoded), "lines": len(content.splitlines())}
    return bundle


def bundle_digest(bundle: dict) -> str:
    return version_of_text("\n".join(f"{rel}:{bundle[rel]['digest']}" for rel in sorted(bundle)))


def _rename(source: Path, dest: Path) -> None:
    for attempt in range(4):
        try:
            source.rename(dest)
            return
        except PermissionError:
            if attempt == 3:
                raise
            time.sleep(0.05)


def _guard_copy_entries(folder: str, entries: list[str]) -> set[str]:
    for entry in entries:
        if (Path(folder) / entry).is_junction():
            raise Refused(f"技能目录中含有无法安全复制的目录联接：{entry}", 400)
    return set()


def write_skill_bundle(
    name: str,
    files: dict[str, str],
    *,
    base_dir: Path | None = None,
    deleted_files: list[str] | None = None,
    create_only: bool = False,
    carry_from: Path | None = None,
) -> dict[str, dict[str, Any]]:
    """Stage changes on a full copy, then swap the folder.

    `carry_from` is another copy of the same skill: its files that are not in `files`
    (pictures and other non-text files) are copied over as they are.
    """
    root = (base_dir or library_dir()).resolve()
    target = root / validate_skill_name(name)
    if create_only and (target.exists() or target.is_symlink()):
        raise Refused(f"技能目录 {name} 已存在", 409)
    current = read_skill_bundle(name, base_dir=root)
    deleted = list(current.keys() - files.keys()) if deleted_files is None else deleted_files
    if ENTRY not in files and (ENTRY not in current or ENTRY in deleted):
        raise Refused("技能目录必须包含 SKILL.md", 400)
    validate_change_paths(target, [*files, *deleted], current)
    prepared = bundle_for_files(files, current)
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=root, prefix=f".stage-{name}-", ignore_cleanup_errors=True) as scratch:
        staged = Path(scratch) / name
        if target.exists():
            shutil.copytree(target, staged, symlinks=True, ignore=_guard_copy_entries)
        else:
            staged.mkdir()
        for rel in deleted:
            (staged / rel).unlink(missing_ok=True)
        for rel, meta in prepared.items():
            if meta != current.get(rel):
                dest = staged / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(meta["content"].encode("utf-8"))
        if carry_from is not None:
            for path in _iter_files(carry_from):
                rel = path.relative_to(carry_from).as_posix()
                if rel not in files:
                    dest = staged / rel
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(path, dest)

        # Keep the backup outside scratch so even a failed restore leaves it recoverable.
        backup = root / f".previous-{name}-{uuid4().hex}"
        if not create_only and target.exists():
            _rename(target, backup)
        try:
            _rename(staged, target)
        except OSError as error:
            if create_only and target.exists():
                raise Refused(f"技能目录 {name} 已存在", 409) from error
            if backup.exists():
                _rename(backup, target)
            raise
        if backup.exists():
            shutil.rmtree(backup, ignore_errors=True)

    return {**{rel: meta for rel, meta in current.items() if rel not in deleted}, **prepared}


def copy_skill_to_publish(name: str) -> str | None:
    """Publish a cultivated skill folder into AIPM_MEMORY_PUBLISH_DIR when configured."""
    dest_root = publish_dir()
    if dest_root is None:
        return None
    if dest_root == library_dir():
        return str(dest_root / name)
    bundle = read_skill_bundle(name)
    if not bundle:
        raise Refused(f"技能 {name} 在主技能库中不存在，无法发布", 404)
    files = {rel: meta["content"] for rel, meta in bundle.items()}
    write_skill_bundle(name, files, base_dir=dest_root, carry_from=library_dir() / name)
    return str(dest_root / name)


def compute_unified_diff(
    current_files: dict[str, str],
    final_files: dict[str, str],
) -> tuple[str, dict[str, int]]:
    """Compute unified diff across all changed/added/deleted files plus line stats."""
    all_paths = sorted(set(current_files) | set(final_files), key=lambda p: (p != ENTRY, p))
    chunks: list[str] = []
    added_lines = 0
    removed_lines = 0
    changed_files = 0

    for path in all_paths:
        old_text = current_files.get(path)
        new_text = final_files.get(path)
        if old_text is not None:
            old_text = old_text.replace("\r\n", "\n").replace("\r", "\n")
        if new_text is not None:
            new_text = new_text.replace("\r\n", "\n").replace("\r", "\n")
        if old_text == new_text:
            continue
        changed_files += 1
        old_lines = (old_text or "").splitlines(keepends=True)
        new_lines = (new_text or "").splitlines(keepends=True)
        diff = list(
            difflib.unified_diff(
                old_lines,
                new_lines,
                fromfile=f"a/{path}" if old_text is not None else "/dev/null",
                tofile=f"b/{path}" if new_text is not None else "/dev/null",
                n=3,
            )
        )
        for line in diff:
            if line.startswith("+") and not line.startswith("+++"):
                added_lines += 1
            elif line.startswith("-") and not line.startswith("---"):
                removed_lines += 1
        chunks.append("".join(diff))

    return "\n".join(chunks).strip(), {
        "changed_files": changed_files,
        "added_lines": added_lines,
        "removed_lines": removed_lines,
    }


def remove_skill_folder_if_empty(name: str, *, base_dir: Path | None = None) -> None:
    root = (base_dir or library_dir()).resolve()
    folder = root / name
    if folder.is_dir():
        shutil.rmtree(folder, ignore_errors=True)
