"""Back up the database and restore a backup.

    python database/backup.py al [hedef]      # varsayılan hedef: database/backups/
    python database/backup.py yukle <yedek>
"""

import argparse
from contextlib import closing
from datetime import datetime
from pathlib import Path
import sqlite3
import sys
import time

HERE = Path(__file__).resolve().parent
ROOT_DIR = HERE.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from database.init_db import DB_PATH, SCHEMA_PATH, migrate_schema
from hesap.dates import APP_TIMEZONE


LOCK_TIMEOUT = 10  # saniye
REQUIRED_TABLES = {"businesses", "users", "categories", "customers", "transactions", "invoices"}


class BackupError(Exception):
    """Nothing was backed up or restored; the message is for the user."""


def _copy(source: sqlite3.Connection, target: sqlite3.Connection) -> None:
    """Copy with SQLite's backup API, which gives one consistent state while others use the source."""
    deadline = time.monotonic() + LOCK_TIMEOUT

    def progress(status, _remaining, _total):
        # Kilitli veritabanında backup() kendiliğinden vazgeçmez, sonsuza kadar yeniden dener.
        if status in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED) and time.monotonic() > deadline:
            raise BackupError("Veritabanı kullanımda. Sunucuyu durdurup yeniden deneyin.")

    source.backup(target, progress=progress, sleep=0.05)


def _check(connection: sqlite3.Connection, path: Path) -> None:
    if connection.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
        raise BackupError(f"Dosya bozuk, yedek olarak kullanılamaz: {path}")


def _open_existing(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=LOCK_TIMEOUT)


def backup_database(db_path: Path, target: Path | None = None) -> Path:
    """Copy the whole database to ``target`` (default: ``backups/`` next to it) and return the new file."""
    db_path = Path(db_path)
    if not db_path.is_file():
        raise BackupError(f"Veritabanı bulunamadı: {db_path}")
    if target is None:
        folder = db_path.parent / "backups"
        folder.mkdir(exist_ok=True)
        target = folder / f"{db_path.stem}-{datetime.now(APP_TIMEZONE):%Y%m%d-%H%M%S-%f}.db"
    if not target.parent.is_dir():
        raise BackupError(f"Klasör bulunamadı: {target.parent}")
    try:
        target.open("xb").close()  # var olan bir dosyanın üzerine hiçbir zaman yazılmaz
    except FileExistsError:
        raise BackupError(f"Bu dosya zaten var, üzerine yazılmadı: {target}") from None
    try:
        with closing(_open_existing(db_path)) as source, closing(sqlite3.connect(target)) as copy:
            _copy(source, copy)
            _check(copy, db_path)
    except BaseException:
        target.unlink()
        raise
    return target


def _columns(connection: sqlite3.Connection) -> dict[str, set[str]]:
    tables = [row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
    return {table: {row[1] for row in connection.execute("SELECT * FROM pragma_table_info(?)", (table,))}
            for table in tables}


def _upgrade(connection: sqlite3.Connection, path: Path) -> None:
    """Bring a backup of an older version to the current schema; refuse any other file."""
    if not REQUIRED_TABLES <= _columns(connection).keys():
        raise BackupError(f"Bu dosya bir Hesap yedeği değil: {path}")
    schema = SCHEMA_PATH.read_text(encoding="utf-8")
    connection.executescript(schema)
    migrate_schema(connection)
    connection.commit()
    found = _columns(connection)
    with closing(sqlite3.connect(":memory:")) as reference:
        reference.executescript(schema)
        for table, columns in _columns(reference).items():
            if columns - found[table]:
                raise BackupError(f"Bu dosya bir Hesap yedeği değil: {path}")
            if found[table] - columns:
                raise BackupError(f"Yedek, uygulamanın daha yeni bir sürümünden alınmış: {path}")


def restore_database(source: Path, db_path: Path) -> Path | None:
    """Replace the database with a backup; return the copy of the replaced state (None when there was none).

    The backup is checked and upgraded in memory first, so an unusable file changes nothing.
    """
    source, db_path = Path(source), Path(db_path)
    if not source.is_file():
        raise BackupError(f"Yedek dosyası bulunamadı: {source}")
    if db_path.exists() and source.samefile(db_path):
        raise BackupError("Bu dosya veritabanının kendisi; geri yüklemek için bir yedek seçin.")
    with closing(sqlite3.connect(":memory:")) as restored:
        with closing(_open_existing(source)) as connection:
            _copy(connection, restored)
        _check(restored, source)
        _upgrade(restored, source)

        safety = None
        if db_path.exists():
            with closing(sqlite3.connect(db_path, timeout=LOCK_TIMEOUT)) as current:
                try:
                    current.execute("BEGIN EXCLUSIVE")
                except sqlite3.OperationalError:
                    raise BackupError("Veritabanı kullanımda. Sunucuyu durdurup yeniden deneyin.") from None
                current.rollback()
            safety = backup_database(db_path)
        with closing(sqlite3.connect(db_path, timeout=LOCK_TIMEOUT)) as current:
            _copy(restored, current)
    return safety


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Veritabanını yedekler veya bir yedeği geri yükler.")
    commands = parser.add_subparsers(dest="command", required=True)
    create = commands.add_parser("al", help="veritabanının tam kopyasını alır")
    create.add_argument("hedef", nargs="?", type=Path, help="yeni dosyanın yolu (varsayılan: database/backups/)")
    restore = commands.add_parser("yukle", help="veritabanını yedekteki hâline döndürür")
    restore.add_argument("yedek", type=Path, help="yedek dosyası")
    args = parser.parse_args(argv)
    try:
        if args.command == "al":
            print(f"Yedek alındı: {backup_database(DB_PATH, args.hedef)}")
        else:
            safety = restore_database(args.yedek, DB_PATH)
            print(f"Yedek geri yüklendi: {args.yedek}")
            if safety:
                print(f"Önceki veritabanının kopyası: {safety}")
    except sqlite3.DatabaseError as error:
        print(f"İşlem yapılmadı: dosya okunamadı veya geçerli bir yedek değil ({error}).", file=sys.stderr)
        return 1
    except (BackupError, OSError) as error:
        print(f"İşlem yapılmadı: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
