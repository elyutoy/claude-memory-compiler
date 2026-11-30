"""Weekly Work snapshot and best-effort replication to the mounted Distrib share."""
import argparse
from contextlib import contextmanager, ExitStack, closing
from datetime import datetime, timedelta
import fcntl
import hashlib
import json
import os
import re
from pathlib import Path
import shutil
import sqlite3
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import traceback
from zoneinfo import ZoneInfo

WORK = Path("/Volumes/Work")
DISTRIB = Path("/Volumes/Distrib")
PROJECT = WORK / "Users/geg/Мои проекты/Ai Projects"
STORE = WORK / "Users/geg/Backups/HybridSystem"
STAMP = PROJECT / "claude-memory-compiler/scripts/.backup-external-last"
ZSTD = "/opt/homebrew/bin/zstd"
FMT = "%Y-%m-%d_%H%M%S"
ZONE = ZoneInfo("Asia/Novosibirsk")
DB_NAMES = ("chroma.sqlite3", "words.sqlite")
BLOCK = 4 * 1024 * 1024
RESERVE = 2 * 1024**3


def digest(stream):
    checksum = hashlib.sha256()
    for block in iter(lambda: stream.read(BLOCK), b""):
        checksum.update(block)
    return checksum.hexdigest()


def require(condition, message):
    if not condition:
        raise ValueError(message)


def inventory(root):
    """Walk with lstat. Never open a symlink target, including archive/.env links."""
    entries = {}

    def visit(path):
        info = path.lstat()
        entries[path.relative_to(root.parent).as_posix()] = (
            info.st_mode, info.st_size, info.st_mtime_ns,
            os.readlink(path) if stat.S_ISLNK(info.st_mode) else None,
        )
        if stat.S_ISDIR(info.st_mode):
            for child in sorted(path.iterdir()):
                visit(child)
        else:
            require(stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode),
                    f"Неподдерживаемый тип файла {path}")

    require(stat.S_ISDIR(root.lstat().st_mode), f"Ожидался каталог {root}")
    visit(root)
    return entries


@contextmanager
def locked(path, wait):
    with path.open("a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        except BlockingIOError:
            yield False
            return
        yield True


def clone_tree(src, staging):
    before = inventory(src)
    if src.name == "database":
        require(all(link is None and not key.endswith(("-wal", "-shm", "-journal"))
                    for key, (_, _, _, link) in before.items()), "База изменила формат хранения")
    subprocess.run(["/bin/cp", "-cRp", str(src), str(staging / src.name)],
                   check=True, timeout=300)
    require(before == inventory(src), f"Во время снимка изменился {src}")
    copied = inventory(staging / src.name)
    # APFS may give cloned directories a different allocation size.
    def contents(entries):
        return {name: (stat.S_IFMT(mode), size if stat.S_ISREG(mode) else 0, link)
                for name, (mode, size, _, link) in entries.items()}
    require(contents(before) == contents(copied), f"Неполный снимок {src}")
    return copied


def verify_archive(archive, expected):
    pending = dict(expected)
    with subprocess.Popen([ZSTD, "-qdc", str(archive)], stdout=subprocess.PIPE) as proc:
        with tarfile.open(fileobj=proc.stdout, mode="r|", bufsize=1024**2) as tar:
            for member in tar:
                value = pending.pop(member.name)
                if member.isfile():
                    require(digest(tar.extractfile(member)) == value, f"Ошибка SHA-256 {member.name}")
                elif member.issym():
                    require(value == ("link", member.linkname), f"Ошибка ссылки {member.name}")
                else:
                    require(member.isdir() and value == ("dir",), f"Ошибка типа {member.name}")
        while proc.stdout.read(BLOCK):
            pass
        require(proc.wait() == 0 and not pending, "Архив прочитан не полностью")


def capture(project, store):
    stamp = datetime.now(ZONE).strftime(FMT)
    src = project / "Hybrid System/database"
    with tempfile.TemporaryDirectory(prefix=".work-", dir=store) as temporary:
        staging = Path(temporary)
        with ExitStack() as locks:
            for name in DB_NAMES:
                db = locks.enter_context(closing(sqlite3.connect(
                    (src / name).as_uri() + "?mode=rw", uri=True, timeout=10)))
                require(db.execute("pragma journal_mode").fetchone() == ("delete",),
                        f"Для режима журнала {name} нужен другой способ снимка")
                db.execute("begin immediate")
            entries = clone_tree(src, staging)
        for name in ("archive", "Writing"):
            entries.update(clone_tree(project / name, staging))
        size = sum(s for mode, s, _, _ in entries.values() if stat.S_ISREG(mode))
        require(shutil.disk_usage(store).free >= size + RESERVE,
                "На Work мало места для нового снимка и резерва")
        for name in DB_NAMES:
            uri = (staging / "database" / name).as_uri() + "?mode=ro&immutable=1"
            with closing(sqlite3.connect(uri, uri=True)) as db:
                require(db.execute("pragma quick_check").fetchall() == [("ok",)],
                        f"Проверка SQLite не прошла для {name}")
        ready = staging / "publish"
        ready.mkdir()
        archive = ready / f"HybridSystem_{stamp}.tar.zst"
        expected = {}
        sums = []
        with subprocess.Popen([ZSTD, "-q", "-5", "-T2", "-o", str(archive)],
                              stdin=subprocess.PIPE) as proc:
            with tarfile.open(fileobj=proc.stdin, mode="w|", bufsize=1024**2) as tar:
                for name, (mode, _, _, link) in entries.items():
                    path = staging / name
                    if stat.S_ISREG(mode):
                        with path.open("rb") as stream:
                            expected[name] = digest(stream)
                        sums.append(f"{expected[name]}  {name}\n")
                    else:
                        expected[name] = ("dir",) if stat.S_ISDIR(mode) else ("link", link)
                    tar.inodes.clear()  # Store hard-linked regular files as independently restorable entries.
                    tar.add(path, arcname=name, recursive=False)
                manifest = staging / "SHA256SUMS"
                manifest.write_bytes("".join(sums).encode())
                with manifest.open("rb") as stream:
                    expected["SHA256SUMS"] = digest(stream)
                tar.add(manifest, arcname=manifest.name)
            proc.stdin.close()
            require(proc.wait() == 0, "Сжатие не завершилось")
        verify_archive(archive, expected)
        with archive.open("rb") as stream:
            checksum = digest(stream)
            os.fsync(stream.fileno())
        meta = dict(timestamp=stamp, archive=archive.name, archive_bytes=archive.stat().st_size,
                    archive_sha256=checksum, uncompressed_bytes=size,
                    includes=["database", "archive", "Writing"], sqlite_quick_check=list(DB_NAMES))
        write_metadata(ready, meta)
        out = store / stamp
        require(not out.exists(), f"Снимок уже существует {out}")
        ready.rename(out)
        return out


def write_metadata(folder, meta):
    with (folder / "snapshot.json").open("x", encoding="utf-8") as stream:
        json.dump(meta, stream, ensure_ascii=False, indent=2)
        stream.flush()
        os.fsync(stream.fileno())


def metadata(folder):
    meta = json.loads((folder / "snapshot.json").read_text())
    name = meta["archive"]
    require(meta["timestamp"] == folder.name and Path(name).name == name
            and name.endswith(".tar.zst"), "Некорректный паспорт снимка")
    require((folder / name).stat().st_size == meta["archive_bytes"], "Неверный размер снимка")
    return meta


def latest(store):
    for folder in sorted(store.glob("????-??-??_??????"), reverse=True):
        if (folder / "snapshot.json").is_file():
            metadata(folder)
            return folder
    return None


def replicate(folder, parent, meta):
    target = parent / folder.name
    if target.exists():
        require(metadata(target) == meta, "На Distrib уже есть другой результат с этой датой")
        return
    require(shutil.disk_usage(parent).free >= meta["archive_bytes"] + RESERVE, "Мало места на Distrib")
    with tempfile.TemporaryDirectory(prefix=".sending-", dir=parent) as temporary:
        transfer = Path(temporary)
        name = meta["archive"]
        with (folder / name).open("rb") as source, (transfer / name).open("xb") as dest:
            shutil.copyfileobj(source, dest, BLOCK)
            dest.flush()
            os.fsync(dest.fileno())
        with (transfer / name).open("rb") as copied:
            try:
                fcntl.fcntl(copied, fcntl.F_NOCACHE, 1)
            except (AttributeError, OSError):
                pass
            require(digest(copied) == meta["archive_sha256"], "Не совпала SHA-256 при чтении с Distrib")
        write_metadata(transfer, meta)
        require(json.loads((transfer / "snapshot.json").read_text()) == meta, "Ошибка паспорта на Distrib")
        transfer.rename(target)


def run(catchup):
    require(WORK.is_mount(), "Том Work недоступен")
    STORE.mkdir(exist_ok=True, parents=True)
    # This gate is only for mount events. A scheduled run always captures Work first.
    if catchup:
        for _ in range(12):
            if DISTRIB.is_mount():
                break
            time.sleep(5)
        else:
            return 0
    with locked(STORE / ".capture.lock", wait=not catchup) as acquired:
        if not acquired:
            return 0
        folder = latest(STORE) if catchup else None
        if folder:
            created = datetime.strptime(folder.name, FMT).replace(tzinfo=ZONE)
            if datetime.now(ZONE) - created >= timedelta(days=int(os.getenv("BACKUP_STALE_DAYS", "6"))):
                folder = None
        if folder is None:
            folder = capture(PROJECT, STORE)
            print(f"Work — снимок {folder.name} сохранён и проверен.", flush=True)
    try:
        if not DISTRIB.is_mount():
            print("Distrib — диск отключён. Снимок ждёт подключения.")
            return 0
        with locked(STORE / ".distrib.lock", wait=False) as acquired:
            if not acquired:
                print("Distrib — идёт другая передача. Свежий снимок доступен на Work.")
                return 0
            folder = latest(STORE)
            meta = metadata(folder)
            mounts = subprocess.check_output(["/sbin/mount", "-t", "smbfs"], text=True)
            share = r"^//(?:[^/]*@)?gigageg\.local\.?(?::445)?/distrib on /Volumes/Distrib \(smbfs,"
            require(any(re.match(share, line, re.IGNORECASE) for line in mounts.splitlines()),
                    "Том Distrib не является ожидаемым SMB-ресурсом")
            external = DISTRIB / "backup" / "HybridSystem_snapshots"
            require((DISTRIB / "backup").is_dir(), "Каталог backup на Distrib недоступен")
            external.mkdir(exist_ok=True)
            existing = (external / folder.name).is_dir()
            replicate(folder, external, meta)
            # The historical stamp means BOTH database and archive are present externally.
            if "archive" in meta.get("includes", []):
                STAMP.touch(exist_ok=True)
                stamp_time = datetime.strptime(folder.name, FMT).replace(tzinfo=ZONE).timestamp()
                os.utime(STAMP, (stamp_time, stamp_time))
            if not existing or not catchup:
                print(f"Distrib — подтверждена дополнительная копия {folder.name}.")
        return 0
    except Exception as err:
        traceback.print_exc(file=sys.stderr)
        print(f"⚠️ Снимок {folder.name} есть на Work. Дополнительная копия на Distrib не подтверждена ({err}).")
        return 2


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--if-stale", action="store_true")
    args = parser.parse_args()
    os.umask(0o077)
    try:
        sys.exit(run(args.if_stale))
    except Exception as err:
        traceback.print_exc(file=sys.stderr)
        print(f"🔴 Бэкап на Work — ошибка ({err}). См. backup-external.log.")
        sys.exit(1)
