"""db.connect의 테이블 준비 — DB 파일마다 한 번만 하고, 못 마쳤거나 파일이 바뀌면 다시 한다 (MB6GBCZC-JZVB)."""
import os
import shutil
import sqlite3
import threading
import time

import pytest

import db as dbmod
from conftest import mk

T0 = "2026-10-01T09:00:00+0900"


def _old_db(path, iid="OLD"):
    """뒤에 더해진 열이 없고 백필할 값이 있는 옛 DB."""
    con = sqlite3.connect(path)
    con.execute("PRAGMA journal_mode=WAL")
    con.executescript(dbmod.SCHEMA)
    con.execute("INSERT INTO issues (id,title,state,created_at,updated_at,execution_attempt) "
                "VALUES (?,?,'todo',?,?,3)", (iid, iid, T0, T0))
    con.commit()
    con.close()


def _row(con, iid="OLD"):
    return tuple(con.execute("SELECT todo_since, claim_count, reviewer FROM issues WHERE id=?", (iid,)).fetchone())


READY = (T0, 3, None)


def test_다른_연결이_쓰는_중에도_조회는_기다리지_않는다(client, tmp_path, monkeypatch):
    iid = mk(client)["id"]
    w = sqlite3.connect(str(tmp_path / "tt.db"), isolation_level=None)
    w.execute("BEGIN IMMEDIATE")
    try:
        for path, restarted in ((f"/issues/{iid}", False), ("/issues", False), ("/issues", True)):
            if restarted:  # 최신 DB면 서버를 다시 띄운 직후에도 기다리지 않는다
                monkeypatch.setattr(dbmod, "_prepared", {}, raising=False)
            t = time.monotonic()
            assert client.get(path).status_code == 200
            assert time.monotonic() - t < 2, path  # 잠금 대기 제한은 5초다
    finally:
        w.close()


def test_여러_스레드가_처음_열어도_준비는_한_번이고_모두_준비된_DB를_쓴다(tmp_path, monkeypatch):
    p, n = str(tmp_path / "tt.db"), 8
    _old_db(p)
    real, calls = dbmod._prepare, []
    monkeypatch.setattr(dbmod, "_prepare", lambda con: calls.append(1) or real(con))
    gate, got = threading.Barrier(n), []

    def go():
        gate.wait()
        try:
            con = dbmod.connect(p)
            got.append(_row(con))
            con.close()
        except Exception as e:  # noqa: BLE001 — 스레드의 실패를 본문에서 보이게
            got.append(repr(e))

    ts = [threading.Thread(target=go) for _ in range(n)]
    [t.start() for t in ts]
    [t.join(30) for t in ts]
    assert got == [READY] * n
    assert len(calls) == 1


@pytest.mark.parametrize("undo", ["ALTER TABLE issues DROP COLUMN reviewer", "UPDATE issues SET todo_since=NULL",
                                  "ALTER TABLE issues DROP COLUMN claim_count"], ids=["열", "todo_since", "claim_count"])
def test_잠금으로_준비를_못_마쳤으면_다음_연결이_다시_한다(tmp_path, monkeypatch, undo):
    p = str(tmp_path / "tt.db")
    _old_db(p)
    dbmod.connect(p).close()
    w = sqlite3.connect(p, isolation_level=None)
    w.execute(undo)
    monkeypatch.setattr(dbmod, "_prepared", {}, raising=False)  # 서버를 다시 띄운 상태
    w.execute("BEGIN IMMEDIATE")
    real = sqlite3.connect
    monkeypatch.setattr(dbmod.sqlite3, "connect", lambda path: real(path, timeout=0.01))
    held = dbmod.connect(p)
    w.execute("ROLLBACK")
    w.close()
    held.execute("BEGIN IMMEDIATE")  # 트랜잭션이 열린 채로 나오면 쓰기 API가 500을 낸다(리뷰 24798)
    held.close()
    con = dbmod.connect(p)
    assert _row(con) == READY
    con.close()


def test_claim_count_백필이_실패하면_다음_연결이_다시_한다(tmp_path):
    p = str(tmp_path / "tt.db")
    _old_db(p)
    w = sqlite3.connect(p)
    w.execute("CREATE TRIGGER t BEFORE UPDATE ON issues BEGIN SELECT RAISE(ABORT, 'x'); END")
    with pytest.raises(sqlite3.IntegrityError):
        dbmod.connect(p)
    w.execute("DROP TRIGGER t")
    w.close()
    con = dbmod.connect(p)
    assert _row(con) == READY
    con.close()


def _delete(p, _):
    for s in ("", "-wal", "-shm"):
        if os.path.exists(p + s):
            os.remove(p + s)


def _latest_with_missing_todo_since(p, old, put):
    """테이블 정의와 WAL까지 지금 DB와 같고 채울 값만 있는 백업."""
    for _ in range(2):  # 준비를 마치고 WAL을 본 파일에 합친다
        con = dbmod.connect(old)
        con.execute("UPDATE issues SET todo_since=NULL")
        con.commit()
        con.close()
    put(old, p)


def _overwrite_latest_without_wal(p, old):
    dbmod.connect(old).close()
    con = sqlite3.connect(old)
    con.execute("PRAGMA journal_mode=DELETE")
    con.close()
    shutil.copyfile(old, p)


@pytest.mark.parametrize("swap", [_delete, lambda p, old: shutil.copyfile(old, p),
                                  lambda p, old: _latest_with_missing_todo_since(p, old, os.replace),
                                  lambda p, old: _latest_with_missing_todo_since(p, old, shutil.copyfile),
                                  _overwrite_latest_without_wal],
                         ids=["지움", "옛 DB를 덮어씀", "정의가 같은 DB로 바꿈", "정의가 같은 DB를 덮어씀", "WAL이 아닌 최신 DB를 덮어씀"])
def test_DB_파일이_바뀌면_다시_준비한다(tmp_path, swap):
    p, old = str(tmp_path / "tt.db"), str(tmp_path / "old.db")
    _old_db(old)
    dbmod.connect(p).close()  # 준비를 마쳤다고 기억한 상태
    swap(p, old)
    con = dbmod.connect(p)
    rows = [_row(con)] if con.execute("SELECT 1 FROM issues").fetchone() else []
    mode = con.execute("PRAGMA journal_mode").fetchone()[0]
    con.close()
    assert (rows, mode) == ([] if swap is _delete else [READY], "wal")
