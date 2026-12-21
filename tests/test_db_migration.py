"""DB 구조 변경(마이그레이션) 규칙 (케이스 28~32). 로드맵 2단계 D4.

- 예전 구조(0번) DB를 열면: 바꾸기 직전 자동 백업 → 칸 5개 추가 + 네트워크 표 4개 생성 → 1번
- 기존 데이터는 그대로, 두 번 열어도 다시 바뀌지 않음
"""
import sqlite3

import pytest

from assetscope import db

NEW_ASSET_COLUMNS = {"state", "vpc_id", "subnet_id", "public_ip", "security_group_ids"}
NETWORK_TABLES = {"security_groups", "security_group_rules", "network_interfaces", "elastic_ips"}

# 로드맵 1단계(main 3d9421d)까지 쓰던 표 구조를 그대로 옮겨 둔 것. 버전 번호는 0(기본값)
V0_SCHEMA = """
CREATE TABLE assets (
    asset_id TEXT PRIMARY KEY,
    aws_account_id TEXT DEFAULT '', region TEXT DEFAULT '', resource_type TEXT DEFAULT '',
    instance_id TEXT DEFAULT '', name TEXT DEFAULT '', private_ip TEXT DEFAULT '',
    department TEXT DEFAULT '', owner TEXT DEFAULT '', service_name TEXT DEFAULT '',
    criticality TEXT DEFAULT '', software TEXT DEFAULT '', software_version TEXT DEFAULT '',
    lifecycle_status TEXT DEFAULT 'Active',
    aws_last_seen TEXT DEFAULT '', aws_missing_since TEXT DEFAULT '',
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE UNIQUE INDEX uq_assets_aws_resource
    ON assets(aws_account_id, region, resource_type, instance_id) WHERE instance_id != '';
CREATE TABLE import_batches (
    id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT NOT NULL, filename TEXT,
    rows_in_file INTEGER, applied_rows INTEGER, backup_file TEXT, applied_at TEXT NOT NULL);
CREATE TABLE audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT, batch_id INTEGER, asset_id TEXT NOT NULL,
    action TEXT NOT NULL, source TEXT, reason TEXT,
    before_json TEXT, after_json TEXT, applied_at TEXT NOT NULL);
INSERT INTO assets(asset_id, aws_account_id, region, resource_type, instance_id, name, private_ip,
                   department, created_at, updated_at)
    VALUES ('A-0001', '111122223333', 'ap-northeast-2', 'EC2', 'i-0aaaaaaaaaaaaaaa1', 'web-01', '10.0.1.10',
            '플랫폼팀', '2026-12-01T00:00:00+00:00', '2026-12-01T00:00:00+00:00');
INSERT INTO import_batches(source, filename, rows_in_file, applied_rows, backup_file, applied_at)
    VALUES ('EXCEL', 'register_v1.csv', 1, 1, '', '2026-12-01T00:00:00+00:00');
INSERT INTO audit(batch_id, asset_id, action, source, reason, before_json, after_json, applied_at)
    VALUES (1, 'A-0001', 'NEW', 'EXCEL', '', '', '{}', '2026-12-01T00:00:00+00:00');
"""


def make_v0_db(path):
    raw = sqlite3.connect(path)
    raw.executescript(V0_SCHEMA)
    raw.close()
    return path


def tables_of(conn):
    return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def raw_version(path):
    raw = sqlite3.connect(path)
    try:
        return raw.execute("PRAGMA user_version").fetchone()[0]
    finally:
        raw.close()


def test_28_old_db_becomes_v1_and_keeps_data(tmp_path):
    """케이스 28: 0번 DB가 1번이 되고, 칸 5개·표 4개가 생기며, 기존 자산·기록은 그대로입니다."""
    path = make_v0_db(tmp_path / "old.db")
    with db.open_db(path) as conn:
        assert db.schema_version(conn) == db.SCHEMA_VERSION == 1
        assert NEW_ASSET_COLUMNS <= db._columns_of(conn, "assets")
        assert NETWORK_TABLES <= tables_of(conn)
        assert "network_counts" in db._columns_of(conn, "import_batches")

        asset = db.asset_dict(conn, "A-0001")
        assert (asset["name"], asset["private_ip"], asset["department"]) == ("web-01", "10.0.1.10", "플랫폼팀")
        assert all(asset[c] == "" for c in NEW_ASSET_COLUMNS)  # 새 칸은 빈 값으로 시작
        batches, audit = db.load_history(conn)
        assert len(batches) == 1 and len(audit) == 1


def test_29_backup_is_made_before_migration(tmp_path):
    """케이스 29: 바꾸기 직전 DB 옆 backup 폴더에 백업이 생기고, 그 백업은 0번 구조·데이터 그대로입니다."""
    path = make_v0_db(tmp_path / "old.db")
    with db.open_db(path):
        pass
    backups = list((tmp_path / "backup").glob("old_*_before_schema_v1.db"))
    assert len(backups) == 1
    assert raw_version(backups[0]) == 0
    raw = sqlite3.connect(backups[0])
    try:
        assert raw.execute("SELECT name FROM assets WHERE asset_id='A-0001'").fetchone()[0] == "web-01"
        assert "public_ip" not in {r[1] for r in raw.execute("PRAGMA table_info(assets)")}
    finally:
        raw.close()


def test_30_opening_again_changes_nothing(tmp_path):
    """케이스 30: 두 번 열어도 다시 바꾸거나 백업하지 않습니다. 새 DB는 처음부터 1번이고 백업이 없습니다."""
    path = make_v0_db(tmp_path / "old.db")
    with db.open_db(path):
        pass
    db._schema_ready.clear()  # 앱을 다시 켠 것과 같게: 이번 실행의 "확인 완료" 기억을 지움
    with db.open_db(path) as conn:
        assert db.schema_version(conn) == 1
        assert len(db.load_assets(conn)) == 1
    assert len(list((tmp_path / "backup").glob("*.db"))) == 1

    with db.open_db(tmp_path / "fresh.db") as conn:
        assert db.schema_version(conn) == 1
        assert NETWORK_TABLES <= tables_of(conn)
    assert not list((tmp_path / "backup").glob("fresh_*.db"))  # 새 DB는 백업할 것이 없음


def test_31_error_during_migration_leaves_db_at_v0(tmp_path, monkeypatch):
    """케이스 31: 구조를 바꾸던 중 오류가 나면 전부 취소되어 0번 구조 그대로 남습니다."""
    path = make_v0_db(tmp_path / "old.db")
    original = db._migrate_0_to_1

    def broken(conn):
        original(conn)  # 칸 추가·표 생성까지 한 뒤
        raise RuntimeError("일부러 낸 오류")

    monkeypatch.setattr(db, "_migrate_0_to_1", broken)
    with pytest.raises(RuntimeError):
        db.connect(path)
    assert raw_version(path) == 0
    raw = sqlite3.connect(path)
    try:
        assert "public_ip" not in {r[1] for r in raw.execute("PRAGMA table_info(assets)")}
        assert "security_groups" not in {r[0] for r in raw.execute("SELECT name FROM sqlite_master")}
        assert raw.execute("SELECT COUNT(*) FROM assets").fetchone()[0] == 1
    finally:
        raw.close()


def test_32_newer_db_is_refused(tmp_path):
    """케이스 32: 이 프로그램보다 새 구조 번호의 DB는 열지 않고 알려 줍니다."""
    path = tmp_path / "future.db"
    raw = sqlite3.connect(path)
    raw.execute(f"PRAGMA user_version = {db.SCHEMA_VERSION + 1}")
    raw.close()
    with pytest.raises(db.SchemaTooNewError):
        db.connect(path)
