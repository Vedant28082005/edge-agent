"""Node-owned frame sources for POST /v1/vlm/snapshot (contract 1.1.0).

A caller names a source by id; it can never name a path or a URL. The configured source decides where frames come from. Frames
live in RAM for the request only: nothing here writes, caches or logs a frame, a file name or a path.

`FolderSource` replays the images of one directory in name order (the camera-free demo). A USB or Pi camera is another class with
the same two members (`grab`, `online`) registered in `build_sources`; nothing else in the node changes."""
from __future__ import annotations

import asyncio
import os
import re
from pathlib import Path
from typing import Protocol

from . import media

SOURCE_ID = re.compile(r"[A-Za-z0-9_-]{1,32}")
MAX_SOURCES = 8
_EXT = {".jpg", ".jpeg", ".png", ".webp"}


class FrameError(Exception):
    """No readable frame. Fixed text only (the node maps it to 409 source_offline)."""


class FrameSource(Protocol):
    kind: str

    async def grab(self) -> bytes: ...

    def online(self) -> bool: ...


class FolderSource:
    kind = "folder"

    def __init__(self, path: str):
        self.root = Path(path)
        self._i = 0

    def _files(self) -> list[Path]:
        try:
            base = self.root.resolve(strict=True)
            names = sorted(os.listdir(base))
        except OSError:
            return []
        out: list[Path] = []
        for n in names:
            p = base / n
            try:
                real = p.resolve(strict=True)
                if real.suffix.lower() in _EXT and real.is_file() and real.is_relative_to(base) \
                        and real.stat().st_size <= media.MAX_IMAGE_BYTES:
                    out.append(real)
            except OSError:
                continue
        return out

    def online(self) -> bool:
        return bool(self._files())

    def _next(self) -> bytes:
        files = self._files()
        if not files:
            raise FrameError("no_frames")
        p = files[self._i % len(files)]
        self._i += 1
        try:
            return p.read_bytes()
        except OSError as e:
            raise FrameError("unreadable") from e

    async def grab(self) -> bytes:
        return await asyncio.to_thread(self._next)


def validate_sources(raw: object) -> dict:
    """Config check (used by Config.validate): {id: {"kind": "folder", "path": "<absolute dir>"}}, at most 8, no extra keys."""
    if not isinstance(raw, dict) or len(raw) > MAX_SOURCES:
        raise SystemExit("vision-node: sources must be an object with at most 8 entries")
    for sid, spec in raw.items():
        if not isinstance(sid, str) or not SOURCE_ID.fullmatch(sid):
            raise SystemExit("vision-node: bad source id")
        if not isinstance(spec, dict) or set(spec) != {"kind", "path"} or spec["kind"] != "folder" \
                or not isinstance(spec["path"], str) or not (spec["path"].startswith("/") or os.path.isabs(spec["path"])):
            raise SystemExit("vision-node: a source is {\"kind\": \"folder\", \"path\": <absolute directory>}")
    return raw


def build_sources(raw: dict) -> dict[str, FrameSource]:
    return {sid: FolderSource(spec["path"]) for sid, spec in raw.items()}
