"""DB 연결, 표 만들기, 백업, 공통 읽기/쓰기.

- 기본 DB는 프로젝트의 data/assetscope.db 입니다.
- 테스트할 때는 ASSETSCOPE_DB 환경변수로 다른 DB 파일을 지정할 수 있습니다.
- DB 표 구조의 버전은 SQLite 내장 번호(PRAGMA user_version)로 관리합니다.
  0번: 처음 구조(V4) / 1번: 서버 추가 정보 5칸 + 네트워크 표 4개 (로드맵 2단계)
  예전 구조의 DB를 열면 바꾸기 직전에 자동 백업한 뒤 최신 번호로 바꿉니다. 기존 데이터는 그대로 둡니다.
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

SCHEMA_VERSION = 1  # 이 프로그램이 기대하는 DB 구조 번호


class SchemaTooNewError(RuntimeError):
    """DB가 이 프로그램보다 새 버전 구조일 때. (예전 프로그램으로 새 DB를 열면 데이터가 꼬일 수 있어 멈춤)"""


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
        try:
            ensure_schema(conn)
        except BaseException:
            conn.close()  # 구조 확인·변경에 실패하면 연결을 열어 두지 않음
            raise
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


def schema_version(conn) -> int:
    return conn.execute("PRAGMA user_version").fetchone()[0]


def ensure_schema(conn):
    """표가 없으면 만들고, 예전 구조면 최신 구조로 바꿉니다. (여러 번 불러도 결과는 같음)"""
    version = schema_version(conn)
    if version > SCHEMA_VERSION:
        raise SchemaTooNewError(
            f"DB 구조 버전({version})이 이 프로그램({SCHEMA_VERSION})보다 새 버전입니다. 프로그램을 최신으로 바꿔 주세요.")
    if version == SCHEMA_VERSION:
        return
    had_data = _table_exists(conn, "assets")  # 이미 쓰던 DB인지 (새로 만든 빈 파일이면 백업할 것이 없음)
    _create_v0_tables(conn)
    if had_data:
        backup_db(db_file_of(conn), label=f"before_schema_v{SCHEMA_VERSION}")
    with transaction(conn):  # 중간에 실패하면 칸 추가·표 생성 모두 취소되고 0번 그대로 남음
        if version < 1:
            _migrate_0_to_1(conn)
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")


def _table_exists(conn, table) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone() is not None


def _columns_of(conn, table) -> set:
    return {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}


def _create_v0_tables(conn):
    """0번 구조(V4 처음 구조). 새 DB도 이 구조에서 출발해 같은 변경 단계를 거칩니다."""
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


# 1번에서 자산 표에 추가하는 서버 추가 정보 (D1: AWS 우선 정보)
V1_ASSET_COLUMNS = ["state", "vpc_id", "subnet_id", "public_ip", "security_group_ids"]


def _migrate_0_to_1(conn):
    """0번 → 1번: 자산 표에 5칸 추가, 네트워크 표 4개(D2) 생성, 가져오기 기록에 네트워크 건수 칸 추가.

    네트워크 표는 "가장 최근 수집 결과"만 보관합니다. 같은 계정+리전을 새로 가져오면 그 범위만 통째로 교체합니다.
    batch_id는 그 행을 넣은 가져오기 번호입니다.
    """
    existing = _columns_of(conn, "assets")
    for col in V1_ASSET_COLUMNS:
        if col not in existing:
            conn.execute(f"ALTER TABLE assets ADD COLUMN {col} TEXT DEFAULT ''")
    if "network_counts" not in _columns_of(conn, "import_batches"):
        # 네트워크 파일별 반영 건수 (예: {"security_group_rules": 12, ...}) — JSON 글
        conn.execute("ALTER TABLE import_batches ADD COLUMN network_counts TEXT DEFAULT ''")

    # 보안그룹 (서버에 안 붙은 것도 저장)
    conn.execute("""CREATE TABLE IF NOT EXISTS security_groups (
        aws_account_id TEXT NOT NULL, region TEXT NOT NULL, group_id TEXT NOT NULL,
        group_name TEXT DEFAULT '', vpc_id TEXT DEFAULT '', description TEXT DEFAULT '',
        batch_id INTEGER, collected_at TEXT DEFAULT '',
        PRIMARY KEY (aws_account_id, region, group_id))""")
    # 보안그룹 인바운드 규칙: 규칙 하나(허용 대상 하나)당 한 줄
    conn.execute("""CREATE TABLE IF NOT EXISTS security_group_rules (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        aws_account_id TEXT NOT NULL, region TEXT NOT NULL, group_id TEXT NOT NULL,
        protocol TEXT DEFAULT '', from_port TEXT DEFAULT '', to_port TEXT DEFAULT '',
        source TEXT DEFAULT '', source_type TEXT DEFAULT '', description TEXT DEFAULT '',
        batch_id INTEGER, collected_at TEXT DEFAULT '')""")
    conn.execute("""CREATE INDEX IF NOT EXISTS ix_sg_rules_scope
        ON security_group_rules(aws_account_id, region, group_id)""")
    # 네트워크 카드(ENI)
    conn.execute("""CREATE TABLE IF NOT EXISTS network_interfaces (
        aws_account_id TEXT NOT NULL, region TEXT NOT NULL, eni_id TEXT NOT NULL,
        instance_id TEXT DEFAULT '', status TEXT DEFAULT '', private_ip TEXT DEFAULT '',
        public_ip TEXT DEFAULT '', subnet_id TEXT DEFAULT '', vpc_id TEXT DEFAULT '',
        security_group_ids TEXT DEFAULT '', description TEXT DEFAULT '',
        batch_id INTEGER, collected_at TEXT DEFAULT '',
        PRIMARY KEY (aws_account_id, region, eni_id))""")
    # 고정 공인 IP(탄력적 IP)
    conn.execute("""CREATE TABLE IF NOT EXISTS elastic_ips (
        aws_account_id TEXT NOT NULL, region TEXT NOT NULL, allocation_id TEXT NOT NULL,
        public_ip TEXT DEFAULT '', instance_id TEXT DEFAULT '', eni_id TEXT DEFAULT '',
        private_ip TEXT DEFAULT '', batch_id INTEGER, collected_at TEXT DEFAULT '',
        PRIMARY KEY (aws_account_id, region, allocation_id))""")


# ---------------------------------------------------------------- 백업
def backup_db(db_path=None, backup_dir=None, label=""):
    """DB 파일을 backup 폴더(기본: DB 파일 옆)에 복사합니다. 만든 파일 경로를 돌려줍니다.

    label을 주면 파일 이름에 붙여 무엇 때문에 만든 백업인지 알 수 있게 합니다. (예: before_schema_v1)
    """
    db_path = Path(db_path or default_db_path())
    backup_dir = Path(backup_dir or db_path.parent / "backup")
    if not db_path.exists():
        return ""
    backup_dir.mkdir(parents=True, exist_ok=True)
    suffix = f"_{label}" if label else ""
    target = backup_dir / f"{db_path.stem}_{datetime.now().strftime('%Y%m%d_%H%M%S_%f')}{suffix}.db"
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
