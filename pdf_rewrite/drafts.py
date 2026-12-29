"""Unsaved drafts and recent files, kept on disk.

The app itself decides when to write (after every change of the operation
history); this module only knows how to store the data safely:

* ``<data_dir>/drafts/<draft_id>.json`` — one session's operations, the files
  they came from and the files this session wrote.  Directories are 0700 and
  files 0600; a draft is written to a temporary file and moved into place.
* ``<data_dir>/recents.json`` — the last 12 opened files, newest first.

Operations are dataclasses from server.py, pages.py, overlay.py and engine.py.
They are encoded with their type names and rebuilt through a registry the
caller supplies, so this module does not import server.py (which imports it).
"""
from __future__ import annotations

import dataclasses
import hashlib
import json
import logging
import os
import re
import tempfile
import time
from pathlib import Path

VERSION = 1
MAX_RECENTS = 12
ID_RE = re.compile(r"[a-z0-9]+")
REPLAY = {"replay": True}      # metadata of dataclass fields a replay fills in: not stored
log = logging.getLogger("pdf_rewrite")


def valid_id(value) -> bool:
    """A draft id is a file name we made: lower-case letters and digits only."""
    return isinstance(value, str) and 0 < len(value) <= 128 and ID_RE.fullmatch(value) is not None


def sha256(data: bytes) -> str:
    """Of the content itself, not of a path: what was hashed is what gets opened."""
    return hashlib.sha256(data).hexdigest()


def folder_of(path) -> str:
    """The folder a file is in, with the user's home written as ``~``."""
    parent = str(Path(path).parent)
    home = os.path.expanduser("~").rstrip("/") or "/"
    if parent == home:
        return "~"
    if home != "/" and parent.startswith(home + "/"):
        return "~" + parent[len(home):]
    return parent


# --------------------------------------------------------------- typed JSON ----

def encode(value):
    """JSON-compatible form of the dataclasses / tuples / paths in an ops list."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, Path):
        return {"#path": str(value)}
    if isinstance(value, tuple):
        return {"#tuple": [encode(v) for v in value]}
    if isinstance(value, list):
        return [encode(v) for v in value]
    if isinstance(value, dict):
        return {"#dict": [[encode(k), encode(v)] for k, v in value.items()]}
    if dataclasses.is_dataclass(value):
        return {"#type": type(value).__name__,
                "#fields": {f.name: encode(getattr(value, f.name))
                            for f in dataclasses.fields(value)
                            if not f.metadata.get("replay")}}
    raise TypeError(f"cannot store {type(value).__name__}")


def decode(value, registry):
    """Inverse of encode.  registry maps a stored type name to its class."""
    if isinstance(value, list):
        return [decode(v, registry) for v in value]
    if not isinstance(value, dict):
        return value
    if set(value) == {"#path"}:
        return Path(value["#path"])
    if set(value) == {"#tuple"}:
        return tuple(decode(v, registry) for v in value["#tuple"])
    if set(value) == {"#dict"}:
        return {decode(k, registry): decode(v, registry) for k, v in value["#dict"]}
    if set(value) == {"#type", "#fields"}:
        cls = registry[value["#type"]]
        return cls(**{k: decode(v, registry) for k, v in value["#fields"].items()})
    return {k: decode(v, registry) for k, v in value.items()}


def ops_key(ops, signatures=None) -> str:
    """A stable fingerprint of an ops list, for the unsaved-changes check.

    Signature ids are process-local: after a restore the same picture gets a
    fresh id.  Its bytes are what matter, so they (not the id) go into the key.
    """
    data = encode(ops)
    if signatures:
        def normalize(v):
            if isinstance(v, list):
                return [normalize(x) for x in v]
            if isinstance(v, dict):
                if set(v) == {"#type", "#fields"} and v["#type"] == "SigOp":
                    fields = {k: normalize(x) for k, x in v["#fields"].items()}
                    sig = fields.get("sig")
                    if sig in signatures:
                        fields["sig"] = {"#sig": hashlib.sha256(signatures[sig][0]).hexdigest()}
                    return {"#type": "SigOp", "#fields": fields}
                return {k: normalize(x) for k, x in v.items()}
            return v
        data = normalize(data)
    return json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


# --------------------------------------------------------------- files ----

def _write_json(path: Path, data) -> None:
    folder = path.parent
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        os.chmod(folder, 0o700)
    except OSError:
        pass
    fd, tmp = tempfile.mkstemp(dir=str(folder), prefix=".tmp-", suffix=".json")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def write_draft(root: Path, draft_id: str, data: dict) -> None:
    _write_json(Path(root) / "drafts" / f"{draft_id}.json", data)


def delete_draft(root: Path, draft_id: str) -> bool:
    """Remove one draft.  False when there was none."""
    try:
        (Path(root) / "drafts" / f"{draft_id}.json").unlink()
        return True
    except FileNotFoundError:
        return False


def read_draft(root: Path, draft_id: str) -> dict:
    with open(Path(root) / "drafts" / f"{draft_id}.json", encoding="utf-8") as f:
        return json.load(f)


def list_drafts(root: Path | None, open_ids=(), only_path: str | None = None) -> list[dict]:
    """Readable drafts, newest first; broken ones are skipped and left alone."""
    if root is None:
        return []
    try:
        entries = list((Path(root) / "drafts").glob("*.json"))
    except OSError:
        return []
    out = []
    for f in entries:
        draft_id = f.stem
        if draft_id in open_ids or not valid_id(draft_id):
            continue
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or data.get("version") != VERSION:
                raise ValueError("version")
            ops, path = data["ops"], data["path"]
            if not isinstance(ops, list) or not isinstance(path, str):
                raise ValueError("shape")
            saved_at = int(data["saved_at"])
        except (OSError, ValueError, TypeError, KeyError) as ex:
            log.info("draft %s cannot be read: %s", draft_id, type(ex).__name__)
            continue
        if only_path is not None and path != only_path:
            continue
        try:
            mtime = f.stat().st_mtime_ns
        except OSError:
            mtime = 0
        out.append({"id": draft_id, "name": Path(path).name, "folder": folder_of(path),
                    "saved_at": saved_at, "changes": len(ops), "_mtime": mtime})
    out.sort(key=lambda d: (d["saved_at"], d["_mtime"]), reverse=True)
    for d in out:
        del d["_mtime"]
    return out


# --------------------------------------------------------------- recents ----

def load_recents(root: Path | None) -> list[dict]:
    if root is None:
        return []
    try:
        data = json.loads((Path(root) / "recents.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    except (OSError, ValueError) as ex:
        log.info("recent files cannot be read: %s", type(ex).__name__)
        return []
    if not isinstance(data, list):
        return []
    out = []
    for item in data:
        if not isinstance(item, dict) or not isinstance(item.get("path"), str):
            continue
        try:
            opened_at = int(item.get("opened_at", 0))
        except (TypeError, ValueError):
            continue
        path = item["path"]
        out.append({"path": path,
                    "name": str(item.get("name") or Path(path).name),
                    "folder": str(item.get("folder") or folder_of(path)),
                    "opened_at": opened_at})
    return out


def record_recent(root: Path | None, path) -> None:
    if root is None:
        return
    path = str(path)
    items = [r for r in load_recents(root) if r["path"] != path]
    items.insert(0, {"path": path, "name": Path(path).name, "folder": folder_of(path),
                     "opened_at": int(time.time())})
    try:
        _write_json(Path(root) / "recents.json", items[:MAX_RECENTS])
    except Exception as ex:
        log.info("recent files not written: %s", type(ex).__name__)


def existing_recents(root: Path | None) -> list[dict]:
    """Recents whose file is here now; the file itself is left untouched."""
    out = []
    for r in load_recents(root):
        try:
            if not Path(r["path"]).is_file():
                continue
        except OSError:
            continue
        out.append(r)
    return out