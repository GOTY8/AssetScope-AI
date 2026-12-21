"""반영 결과 테스트 (설계 문서 케이스 16~27).

AWS 우선 규칙, 빈 칸, 안 보임 표시, 반영·이력, 백업, 전체 취소, 화면 수정, 조회를 확인합니다.
"""
import sqlite3
from pathlib import Path

import pytest

from assetscope import db, importer, register
from assetscope.fields import STATUS_NEW

from conftest import import_aws, import_excel, read_fixture


def asset(conn, asset_id):
    return db.asset_dict(conn, asset_id)


def audit_rows(conn, asset_id=None):
    """[(자산 ID, 작업 종류), ...] 기록된 순서대로."""
    sql = "SELECT asset_id, action FROM audit"
    rows = conn.execute(sql + (" WHERE asset_id=?" if asset_id else "") + " ORDER BY id",
                        (asset_id,) if asset_id else ()).fetchall()
    return [tuple(r) for r in rows]


def count(conn, table):
    return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


# ================================================================ D. AWS 우선 규칙과 빈 칸
def test_16_aws_checked_name_and_ip_are_not_changed_by_register(after_round1):
    """케이스 16: AWS에서 확인된 자산(AS-002)의 이름·IP는 자산대장으로 바뀌지 않고 참고 문구만 나옵니다."""
    proposals = importer.classify_excel(read_fixture("register_v2.csv"), db.load_assets(after_round1))
    as002 = next(p for p in proposals if p["asset_id"] == "AS-002")
    assert "AWS 값과 다름" in as002["note"]

    import_excel(after_round1, "register_v2.csv")
    assert asset(after_round1, "AS-002")["name"] == "api-01"
    assert asset(after_round1, "AS-002")["private_ip"] == "10.0.1.21"


def test_17_old_instance_id_in_register_does_not_overwrite_aws(after_v2):
    """케이스 17: 자산대장에 남은 옛 Instance ID(i-…05)가 AWS 값(i-…55)을 덮어쓰지 않습니다."""
    as005 = asset(after_v2, "AS-005")
    assert as005["instance_id"] == "i-00000000000000055"
    assert as005["private_ip"] == "10.0.4.20"


def test_18_asset_not_yet_seen_by_aws_can_change_ip(after_v2):
    """케이스 18: 아직 AWS에서 확인된 적 없는 자산(도쿄 AS-006)은 자산대장으로 IP를 바꿀 수 있습니다."""
    as006 = asset(after_v2, "AS-006")
    assert as006["aws_last_seen"] == ""
    assert as006["private_ip"] == "10.1.1.11"
    assert as006["criticality"] == "High"


def test_19_blank_cell_does_not_erase_existing_value(after_v2):
    """케이스 19: 자산대장의 빈 칸(AS-003 담당자)은 기존 값을 지우지 않습니다."""
    assert asset(after_v2, "AS-003")["owner"] == "담당자C"


# ================================================================ E. 안 보임 표시
def test_20_missing_asset_is_flagged_not_deleted(after_round1):
    """케이스 20: 수집 범위 안에서 안 보인 AS-004는 삭제되지 않고 '안 보임' 날짜와 이력만 남습니다."""
    as004 = asset(after_round1, "AS-004")
    assert as004 is not None
    assert as004["aws_missing_since"] != ""
    assert ("AS-004", "AWS_NOT_SEEN") in audit_rows(after_round1)


def test_21_only_the_truly_missing_asset_is_flagged(after_round1):
    """케이스 21: 서버 교체로 연결한 AS-005, 다른 리전 AS-006, Instance ID가 없던 AS-003은 표시하지 않습니다."""
    flagged = [a["asset_id"] for _, a in db.load_assets(after_round1).iterrows() if a["aws_missing_since"]]
    assert flagged == ["AS-004"]


def test_22_flag_is_cleared_and_logged_when_asset_reappears(after_round1):
    """케이스 22: 다음 수집에서 다시 보이면 '안 보임' 표시를 지우고, 이력에 '다시 확인됨'을 남깁니다.
    이력에는 언제부터 안 보였는지도 함께 적힙니다."""
    missing_since = asset(after_round1, "AS-004")["aws_missing_since"]
    import_excel(after_round1, "register_v2.csv")
    import_aws(after_round1, "aws_round2.csv")

    as004 = asset(after_round1, "AS-004")
    assert as004["aws_missing_since"] == ""
    assert as004["aws_last_seen"] != ""
    assert asset(after_round1, "AS-008")["aws_last_seen"] != ""  # 자산대장에 먼저 등록된 뒤 처음 AWS에서 확인됨
    assert audit_rows(after_round1, "AS-004") == [
        ("AS-004", "NEW"), ("AS-004", "AWS_NOT_SEEN"),
        ("AS-004", "UPDATE"),  # 처음 AWS에서 확인되며 서버 상태·VPC·서브넷이 채워짐 (2단계 D1)
        ("AS-004", "AWS_SEEN_AGAIN")]
    reason = after_round1.execute("SELECT reason FROM audit WHERE action='AWS_SEEN_AGAIN'").fetchone()[0]
    assert missing_since in reason
    # 처음부터 계속 보이던 자산에는 '다시 확인됨'이 남지 않음
    assert [r for r in audit_rows(after_round1) if r[1] == "AWS_SEEN_AGAIN"] == [("AS-004", "AWS_SEEN_AGAIN")]


# ================================================================ F. 반영, 백업, 전체 취소
def test_23_link_fills_or_replaces_instance_and_new_asset_gets_next_id(after_v1):
    """케이스 23: 연결하면 Instance ID를 채우거나(AS-003) 교체하고(AS-005),
    새 자산은 다음 번호(AS-007)를 받으며, 이력이 종류별로 남습니다."""
    result = import_aws(after_v1, "aws_round1.csv")
    assert result["applied"] == 5  # 변경 2 + 연결 2 + 신규 1 (AS-001은 2단계 D1부터 서버 상태 등이 채워져 "변경")

    assert asset(after_v1, "AS-003")["instance_id"] == "i-00000000000000003"
    assert asset(after_v1, "AS-005")["instance_id"] == "i-00000000000000055"
    assert asset(after_v1, "AS-007")["name"] == "batch-02"

    batch_audit = after_v1.execute("SELECT asset_id, action FROM audit WHERE batch_id=? ORDER BY asset_id",
                                   (result["batch_id"],)).fetchall()
    assert [tuple(r) for r in batch_audit] == [
        ("AS-001", "UPDATE"), ("AS-002", "UPDATE"), ("AS-003", "LINK"), ("AS-004", "AWS_NOT_SEEN"), ("AS-005", "LINK"), ("AS-007", "NEW"),
    ]


def test_24_backup_is_made_next_to_the_db_in_use(tmp_path, conn):
    """케이스 24: 반영 직전 백업이 생기고, 위치는 사용 중인 DB 옆 backup 폴더입니다. (data/backup 아님)
    백업에는 반영 전 상태가 들어 있습니다."""
    real_backup_dir = db.PROJECT_ROOT / "data" / "backup"
    real_before = sorted(real_backup_dir.glob("*")) if real_backup_dir.exists() else []

    first = import_excel(conn, "register_v1.csv")
    second = import_aws(conn, "aws_round1.csv")

    for result in (first, second):
        backup = Path(result["backup_file"])
        assert backup.exists()
        assert backup.parent == tmp_path / "backup"
    real_after = sorted(real_backup_dir.glob("*")) if real_backup_dir.exists() else []
    assert real_after == real_before  # 실제 data/backup 폴더에는 아무것도 생기지 않음

    def assets_in(path):
        with sqlite3.connect(path) as b:
            return b.execute("SELECT COUNT(*) FROM assets").fetchone()[0]

    assert assets_in(first["backup_file"]) == 0   # 첫 등록 전: 빈 자산대장
    assert assets_in(second["backup_file"]) == 6  # AWS 반영 전: 자산 6개


@pytest.mark.parametrize("bad_decision", [
    {"proposal": {"row_no": 99, "status": "변경", "asset_id": "AS-999", "changes": {}, "new_values": {}},
     "action": "update"},                                       # DB에 없는 자산을 고치려 함
    {"proposal": {"row_no": 99, "status": STATUS_NEW, "asset_id": "AS-001", "changes": {},
                  "new_values": {"asset_id": "AS-001", "name": "dup"}},
     "action": "new"},                                          # 이미 쓰는 자산 ID로 신규 등록
], ids=["unknown_asset", "duplicate_asset_id"])
def test_25_error_during_apply_cancels_everything(after_v1, bad_decision):
    """케이스 25: 반영 중 오류가 나면 자산·가져오기 기록·이력 모두 반영 전 그대로입니다."""
    proposals, not_seen = importer.classify_aws(read_fixture("aws_round1.csv"), db.load_assets(after_v1))
    good = [{"proposal": p, "action": "update"} for p in proposals if p["asset_id"]]  # 동일·변경 (정상)
    before = (db.load_assets(after_v1).to_dict("records"), count(after_v1, "import_batches"), count(after_v1, "audit"))

    with pytest.raises(ValueError):
        register.apply_batch(after_v1, "AWS", "aws_round1.csv", 5, good + [bad_decision], not_seen)

    after = (db.load_assets(after_v1).to_dict("records"), count(after_v1, "import_batches"), count(after_v1, "audit"))
    assert after == before


# ================================================================ G. 화면 수정과 조회
def test_26_manual_edit_rules(after_v1):
    """케이스 26: 화면 수정은 사유가 필수이고, 관리 정보만 고칠 수 있으며, 이력에 '화면 수정'으로 남습니다."""
    with pytest.raises(ValueError, match="사유"):
        register.update_management(after_v1, "AS-001", {"owner": "담당자Z"}, reason="  ")
    with pytest.raises(ValueError, match="관리 정보만"):
        register.update_management(after_v1, "AS-001", {"private_ip": "10.9.9.9"}, reason="IP 정정")

    changed = register.update_management(after_v1, "AS-001", {"owner": "담당자Z"}, reason="담당자 교체")
    assert changed == ["owner"]
    assert asset(after_v1, "AS-001")["owner"] == "담당자Z"
    last = after_v1.execute("SELECT action, reason FROM audit ORDER BY id DESC LIMIT 1").fetchone()
    assert tuple(last) == ("MANUAL", "담당자 교체")


def test_27_inspection_views_and_search(after_round1):
    """케이스 27: 점검용 보기 3종과 키워드·부서 검색 결과."""
    assets = db.load_assets(after_round1)

    def ids(**kw):
        return list(register.filter_assets(assets, **kw)["asset_id"])

    assert ids(special="AWS에서 안 보임") == ["AS-004"]
    assert ids(special="AWS 미확인(엑셀로만 등록)") == ["AS-004", "AS-006"]
    assert ids(special="담당 부서 미입력") == ["AS-007"]
    assert ids(text="batch") == ["AS-004", "AS-007"]
    assert ids(dept="개발") == ["AS-002", "AS-003", "AS-006"]
