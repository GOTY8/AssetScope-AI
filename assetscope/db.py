"""DB 연결, 표 만들기, 백업, 공통 읽기/쓰기.

- 기본 DB는 프로젝트의 data/assetscope.db 입니다.
- 테스트할 때는 ASSETSCOPE_DB 환경변수로 다른 DB 파일을 지정할 수 있습니다.
"""
import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = PROJECT_ROOT / "data"

_schema_ready = set()  # 이번 실행에서 표 확인을 마친 DB 파일 (화면이 새로 그려질 때마다 반복하지 않도록)


def default_db_path() -> Path:
    """지금 사용할 DB 파일 경로. (ASSETSCOPE_DB 환경변수가 있으면 그 파일)"""
    return Path(os.environ.get("ASSETSCOPE_DB") or DATA_DIR / "assetscope.db")


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ---------------------------------------------------------------- 연결
def connect(db_path=None):
    """DB에 연결합니다. 다 쓰면 conn.close()가 필요합니다. (가능하면 open_db를 쓰세요)"""
    path = Path(db_path or default_db_path())
    path.parent.mkdir(parents=True, exist_ok=True)
    existed = path.exists()
    conn = sqlite3.connect(path, isolation_level=None)  # 트랜잭션은 직접 BEGIN/COMMIT
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    key = str(path.resolve())
    if key not in _schema_ready or not existed:
        ensure_schema(conn)
        _schema_ready.add(key)
    return conn


@contextmanager
def open_db(db_path=None):
    """with open_db() as conn: ... 블록이 끝나면 연결을 자동으로 닫습니다."""
    conn = connect(db_path)
    try:
        yield conn
    finally:
        conn.close()


@contextmanager
def transaction(conn):
    """블록 안의 변경을 한 번에 반영합니다. 중간에 오류가 나면 전부 취소합니다."""
    conn.execute("BEGIN")
    try:
        yield
    except BaseException:
        conn.rollback()
        raise
    conn.commit()


def db_file_of(conn) -> Path:
    """이 연결이 실제로 열고 있는 DB 파일 경로."""
    return Path(conn.execute("PRAGMA database_list").fetchone()[2])


def ensure_schema(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS assets (
        asset_id TEXT PRIMARY KEY,
        aws_account_id TEXT DEFAULT '', region TEXT DEFAULT '', resource_type TEXT DEFAULT '',
        instance_id TEXT DEFAULT '', name TEXT DEFAULT '', private_ip TEXT DEFAULT '',
        department TEXT DEFAULT '', owner TEXT DEFAULT '', service_name TEXT DEFAULT '',
        criticality TEXT DEFAULT '', software TEXT DEFAULT '', software_version TEXT DEFAULT '',
        lifecycle_status TEXT DEFAULT 'Active',
        aws_last_seen TEXT DEFAULT '', aws_missing_since TEXT DEFAULT '',
        created_at TEXT NOT NULL, updated_at TEXT NOT NULL)""")
    conn.execute("""CREATE UNIQUE INDEX IF NOT EXISTS uq_assets_aws_resource
        ON assets(aws_account_id, region, resource_type, instance_id) WHERE instance_id != ''""")
    conn.execute("""CREATE TABLE IF NOT EXISTS import_batches (
        id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT NOT NULL, filename TEXT,
        rows_in_file INTEGER, applied_rows INTEGER, backup_file TEXT, applied_at TEXT NOT NULL)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS audit (
        id INTEGER PRIMARY KEY AUTOINCREMENT, batch_id INTEGER, asset_id TEXT NOT NULL,
        action TEXT NOT NULL, source TEXT, reason TEXT,
        before_json TEXT, after_json TEXT, applied_at TEXT NOT NULL)""")


# ---------------------------------------------------------------- 백업
def backup_db(db_path=None, backup_dir=None):
    """반영 직전 DB 파일을 backup 폴더(기본: DB 파일 옆)에 복사합니다. 만든 파일 경로를 돌려줍니다."""
    db_path = Path(db_path or default_db_path())
    backup_dir = Path(backup_dir or db_path.parent / "backup")
    if not db_path.exists():
        return ""
    backup_dir.mkdir(parents=True, exist_ok=True)
    target = backup_dir / f"{db_path.stem}_{datetime.now().strftime('%Y%m%d_%H%M%S_%f')}.db"
    src = sqlite3.connect(db_path)
    dst = sqlite3.connect(target)
    try:
        with dst:
            src.backup(dst)  # 사용 중인 DB도 안전하게 복사
    finally:
        src.close()
        dst.close()
    return str(target)


# ---------------------------------------------------------------- 공통 읽기/쓰기
def load_assets(conn) -> pd.DataFrame:
    df = pd.read_sql_query("SELECT * FROM assets ORDER BY asset_id", conn)
    return df.fillna("")


def load_history(conn):
    """(가져오기 기록, 자산별 변경 기록) 두 표를 돌려줍니다."""
    batches = pd.read_sql_query("SELECT * FROM import_batches ORDER BY id DESC", conn)
    audit = pd.read_sql_query("SELECT * FROM audit ORDER BY id DESC", conn).fillna("")
    return batches, audit


def asset_dict(conn, asset_id):
    row = conn.execute("SELECT * FROM assets WHERE asset_id=?", (asset_id,)).fetchone()
    return dict(row) if row else None


def write_audit(conn, batch_id, asset_id, action, source, reason, before, after):
    conn.execute("INSERT INTO audit(batch_id,asset_id,action,source,reason,before_json,after_json,applied_at)"
                 " VALUES (?,?,?,?,?,?,?,?)",
                 (batch_id, asset_id, action, source, reason,
                  json.dumps(before, ensure_ascii=False) if before else "",
                  json.dumps(after, ensure_ascii=False) if after else "", now_iso()))
