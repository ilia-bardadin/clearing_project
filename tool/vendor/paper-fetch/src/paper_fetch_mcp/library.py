import hashlib
import html
import json
import os
import re
import sqlite3
import stat
import tempfile
import time
import unicodedata
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

from .identity import article_keys, stable_hash
from .models import Artifact, Article, EXTENSION, MIME, PaperResult, VERSION_ORDER
from .network import OPENALEX_ARCHIVE, PLOS_CORPUS, public_url

SCHEMA = """
CREATE TABLE IF NOT EXISTS works (
    key TEXT PRIMARY KEY,
    article TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS aliases (
    alias TEXT NOT NULL,
    work TEXT NOT NULL REFERENCES works(key),
    PRIMARY KEY (alias, work)
);
CREATE TABLE IF NOT EXISTS artifacts (
    work TEXT NOT NULL REFERENCES works(key),
    format TEXT NOT NULL,
    version TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    manifest TEXT NOT NULL,
    PRIMARY KEY (work, format, version)
);
CREATE INDEX IF NOT EXISTS artifacts_by_hash ON artifacts(sha256);
CREATE TABLE IF NOT EXISTS artifact_names (
    number INTEGER PRIMARY KEY,
    manifest TEXT NOT NULL UNIQUE,
    filename TEXT NOT NULL UNIQUE
);
CREATE TABLE IF NOT EXISTS negative (
    key TEXT PRIMARY KEY,
    expires REAL NOT NULL,
    result TEXT NOT NULL
);
"""
NUMBERED_NAME = re.compile(r"^([0-9]{1,18})_")


class Library:
    def __init__(self, root: Path, negative_ttl):
        self.root = root.expanduser().resolve()
        self.negative_ttl = negative_ttl
        self.index = self.root / "index.sqlite3"

    def directory(self, name):
        directory = self.root / name
        directory.mkdir(mode=0o700, exist_ok=True)
        if directory.is_symlink() or not directory.is_dir():
            raise OSError("Invalid library directory")
        return directory

    @contextmanager
    def connect(self, create=False):
        if create:
            self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        for suffix in ("", "-journal", "-wal", "-shm"):
            if self.index.with_name(self.index.name + suffix).is_symlink():
                raise OSError("Invalid library index")
        if not create and not self.index.is_file():
            yield None
            return
        db = sqlite3.connect(self.index, timeout=3)
        try:
            db.execute("PRAGMA foreign_keys=ON")
            db.executescript(SCHEMA)
            with db:
                yield db
        finally:
            db.close()

    def find(self, aliases, formats, versions, short_description=None):
        aliases = list(dict.fromkeys(a for a in aliases if a))
        if not aliases:
            return None
        with self.connect() as db:
            if db is None:
                return None
            mark = ",".join("?" for _ in aliases)
            keys = db.execute(f"SELECT DISTINCT work FROM aliases WHERE alias IN ({mark})", aliases).fetchall()
            if len(keys) != 1:
                return None
            key = keys[0][0]
            record = db.execute("SELECT article FROM works WHERE key=?", (key,)).fetchone()
            rows = db.execute("SELECT format, version, sha256, manifest FROM artifacts WHERE work=?", (key,)).fetchall()
        rows = {(f, v): (digest, manifest) for f, v, digest, manifest in rows}
        for fmt in formats:
            for ver in VERSION_ORDER:
                if ver not in versions or (fmt, ver) not in rows:
                    continue
                digest, manifest = rows[fmt, ver]
                if cached := self.read_artifact(fmt, digest, manifest):
                    article = Article.model_validate_json(record[0])
                    if Path(cached.path).parent != self.root:
                        with self.connect() as db:
                            db.execute("BEGIN IMMEDIATE")
                            row = self.artifact_row(db, key, fmt, ver)
                            cached = self.read_artifact(fmt, *row) if row else None
                            if cached is None:
                                continue
                            cached = self.name_cached(db, cached, row[1], article, short_description)
                    return article, cached
        return None

    def read_artifact(self, fmt, digest, manifest):
        try:
            if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
                return None
            if Path(manifest).name != manifest or not manifest.endswith(".json"):
                return None
            manifest_path = self.root / "manifests" / manifest
            if manifest_path.parent.is_symlink():
                return None
            with regular_file(manifest_path) as stream:
                raw = json.loads(stream.read(1024 * 1024))
            artifact = Artifact.model_validate(raw["artifact"])
            if artifact.sha256 != digest or artifact.format != fmt:
                return None
            path = Path(artifact.path)
            legacy = self.root / "objects" / f"{digest}.{EXTENSION[fmt]}"
            named = path.parent == self.root and NUMBERED_NAME.match(path.name) and path.suffix == legacy.suffix
            if not named and (path != legacy or legacy.parent.is_symlink()):
                return None
            with regular_file(path) as stream:
                if artifact.byte_size != os.fstat(stream.fileno()).st_size:
                    return None
                return artifact if hashlib.file_digest(stream, "sha256").hexdigest() == digest else None
        except (OSError, ValueError, KeyError):
            return None

    def save(self, article, offer, validated, source, response_url, query_alias, short_description=None):
        digest = hashlib.sha256(validated.content).hexdigest()
        aliases = article_keys(article)
        with self.connect(create=True) as db:
            db.execute("BEGIN IMMEDIATE")
            marks = ",".join("?" for _ in aliases)
            keys = db.execute(f"SELECT DISTINCT work FROM aliases WHERE alias IN ({marks})", aliases).fetchall()
            # Ambiguous identifiers must never attach to an unrelated existing work.
            work = keys[0][0] if len(keys) == 1 else aliases[0]
            stored = self.artifact_row(db, work, offer.format, validated.version)
            if stored and (cached := self.read_artifact(offer.format, *stored)):
                db.executemany("INSERT OR IGNORE INTO aliases(alias,work) VALUES (?,?)",
                               [(a, work) for a in [*aliases, query_alias] if a])
                return self.name_cached(db, cached, stored[1], article, short_description)
            blob = self.directory("objects") / f"{digest}.{EXTENSION[offer.format]}"
            manifest_dir = self.directory("manifests")
            same_content = False
            try:
                with regular_file(blob) as stream:
                    same_content = (os.fstat(stream.fileno()).st_size == len(validated.content)
                                    and hashlib.file_digest(stream, "sha256").hexdigest() == digest)
            except OSError:
                pass
            if not same_content:
                atomic_write(blob, validated.content)
            manifest_name = f"{stable_hash(work)}-{offer.format}-{validated.version}.json"
            path, reserved = self.named_path(db, manifest_name, article, offer.format, short_description)
            publish_file(blob, path, replace=reserved)
            host = urlsplit(response_url).hostname
            file_url = offer.url if host in {OPENALEX_ARCHIVE, PLOS_CORPUS} else response_url
            artifact = Artifact(
                path=str(path), format=offer.format, mime_type=MIME[offer.format], byte_size=len(validated.content),
                sha256=digest, version=validated.version, license_url=validated.license_url or offer.license_url,
                discovered_via=[source], host=host,
                landing_url=offer.landing_url or article.landing_url, file_url=public_url(file_url),
                retrieved_at=datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
                identity_evidence=validated.evidence,
            )
            manifest = {"schema_version": "1", "article": article.model_dump(mode="json"),
                        "artifact": artifact.model_dump(mode="json")}
            if offer.related_doi:
                manifest["copy_article"] = offer.article.model_dump(mode="json")
            write_manifest(manifest_dir / manifest_name, manifest)
            db.execute("INSERT INTO works(key,article) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET article=excluded.article",
                       (work, article.model_dump_json()))
            db.executemany("INSERT OR IGNORE INTO aliases(alias,work) VALUES (?,?)",
                           [(a, work) for a in [*aliases, query_alias] if a])
            db.execute("INSERT INTO artifacts(work,format,version,sha256,manifest) VALUES (?,?,?,?,?) "
                       "ON CONFLICT(work,format,version) DO UPDATE SET sha256=excluded.sha256,manifest=excluded.manifest",
                       (work, offer.format, validated.version, digest, manifest_name))
        return artifact

    @staticmethod
    def artifact_row(db, work, fmt, version):
        return db.execute("SELECT sha256, manifest FROM artifacts WHERE work=? AND format=? AND version=?",
                          (work, fmt, version)).fetchone()

    def name_cached(self, db, artifact, manifest, article, short_description):
        original = Path(artifact.path)
        if original.parent == self.root:
            return artifact
        path, reserved = self.named_path(db, manifest, article, artifact.format, short_description)
        publish_file(original, path, replace=reserved)
        manifest_path = self.root / "manifests" / manifest
        with regular_file(manifest_path) as stream:
            record = json.loads(stream.read(1024 * 1024))
        artifact = artifact.model_copy(update={"path": str(path)})
        record["artifact"] = artifact.model_dump(mode="json")
        write_manifest(manifest_path, record)
        return artifact

    def named_path(self, db, manifest, article, fmt, short_description):
        row = db.execute("SELECT filename FROM artifact_names WHERE manifest=?", (manifest,)).fetchone()
        if row:
            filename = Path(row[0])
            if len(filename.parts) != 1 or not NUMBERED_NAME.match(filename.name) or filename.suffix != f".{EXTENSION[fmt]}":
                raise OSError("Invalid article filename in library index")
            return self.root / filename, True
        last_number = db.execute("SELECT COALESCE(max(number), 0) FROM artifact_names").fetchone()[0]
        for entry in self.root.iterdir():
            if match := NUMBERED_NAME.match(entry.name):
                last_number = max(last_number, int(match[1]))
        number = last_number + 1
        filename = article_filename(number, article, fmt, short_description)
        db.execute("INSERT INTO artifact_names(number, manifest, filename) VALUES (?,?,?)",
                   (number, manifest, filename))
        return self.root / filename, False

    def negative(self, key):
        with self.connect() as db:
            row = db.execute("SELECT result FROM negative WHERE key=? AND expires>?", (key, time.time())).fetchone() if db else None
            return PaperResult.model_validate_json(row[0]) if row else None

    def remember_negative(self, key, result):
        if not self.negative_ttl or result.status not in {"not_found", "metadata_only"}:
            return
        now = time.time()
        with self.connect(create=True) as db:
            db.execute("DELETE FROM negative WHERE expires<=?", (now,))
            db.execute("INSERT OR REPLACE INTO negative(key,expires,result) VALUES (?,?,?)",
                       (key, now + self.negative_ttl, result.model_dump_json()))


def article_filename(number, article, fmt, short_description):
    name = article.authors[0] if article.authors else ""
    surname, comma, _ = name.partition(",")
    if not comma:
        parts = name.split()
        if len(parts) > 1:
            if re.fullmatch(r"(?:[A-ZА-ЯЁ]\.?){1,3}", parts[-1]):
                surname = " ".join(parts[:-1])
            else:
                surname = parts[-1]
    author = filename_slug(surname, limit=42) or "unknown-author"
    description = short_description or " ".join(article.title.split(":", 1)[0].split()[:5])
    topic = filename_slug(description.casefold(), limit=86) or "paper"
    year = article.year if article.year is not None and 1000 <= article.year <= 9999 else "unknown-year"
    return f"{number}_{author}_{topic}_{year}.{EXTENSION[fmt]}"


def filename_slug(value, *, limit):
    normalized = unicodedata.normalize("NFKC", html.unescape(value))
    joined = "-".join(re.findall(r"[^\W_]+", normalized))
    return joined.encode("utf-8")[:limit].decode("utf-8", errors="ignore").rstrip("-")


def write_manifest(path, manifest):
    atomic_write(path, (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode())


def publish_file(blob, path, *, replace):
    if not replace:
        os.link(blob, path, follow_symlinks=False)
        return
    with tempfile.TemporaryDirectory(prefix=".paper-link-", dir=path.parent) as temporary:
        linked = Path(temporary) / "content"
        os.link(blob, linked, follow_symlinks=False)
        os.replace(linked, path)


def regular_file(path):
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(path, flags)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise OSError("Not a regular file")
    return os.fdopen(fd, "rb")


def atomic_write(path, content):
    fd, temporary = tempfile.mkstemp(prefix=".paper-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)
