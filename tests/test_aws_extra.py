"""서버 추가 정보 규칙 (케이스 33~38). 로드맵 2단계 D1.

- 서버 상태·VPC·서브넷·공인 IP·보안그룹 목록은 AWS 우선 (엑셀로는 바꿀 수 없음)
- AWS 파일에 그 열이 있으면 빈 칸도 "없음"으로 반영, 열 자체가 없으면(예전 형식) 기존 값 유지
- 값이 바뀌면 "변경"으로 보여 주고 이력에 남김

테스트 파일: aws_extra_round1 → aws_extra_round2, 예전 형식 aws_extra_old_format
공인 IP는 문서 예시용으로 예약된 대역(203.0.113.x)만 사용합니다.
"""
import json

from conftest import import_aws, read_fixture, read_text

from assetscope import db, importer, register
from assetscope.fields import STATUS_CHANGE, STATUS_CHECK, STATUS_NEW, STATUS_SAME

WEB, API = "i-00000000000000101", "i-00000000000000102"


def asset_by_instance(conn, instance_id):
    row = conn.execute("SELECT * FROM assets WHERE instance_id=?", (instance_id,)).fetchone()
    return dict(row)


def classify(conn, name):
    proposals, _ = importer.classify_aws(read_fixture(name), db.load_assets(conn))
    return proposals


def test_33_new_aws_asset_stores_extra_fields(conn):
    """케이스 33: 처음 수집한 서버는 추가 정보 5개를 함께 저장합니다. 보안그룹 목록은 정렬해 ";"로 잇습니다."""
    import_aws(conn, "aws_extra_round1.csv")
    web = asset_by_instance(conn, WEB)
    assert (web["state"], web["vpc_id"], web["subnet_id"], web["public_ip"]) == \
        ("running", "vpc-demo", "subnet-demo-a", "203.0.113.10")
    assert web["security_group_ids"] == "sg-0000000000000000a;sg-0000000000000000b"
    assert asset_by_instance(conn, API)["public_ip"] == ""


def test_34_public_ip_appears_and_disappears_and_state_changes(conn):
    """케이스 34: 공인 IP가 사라지면(빈 칸) 지우고, 새로 생기면 채우며, 중지 상태도 '변경'으로 반영·기록합니다.
    보안그룹 목록은 순서·구분자만 다르면 '변경'이 아닙니다."""
    import_aws(conn, "aws_extra_round1.csv")
    proposals = classify(conn, "aws_extra_round2.csv")
    assert [p["status"] for p in proposals] == [STATUS_CHANGE, STATUS_CHANGE]
    assert proposals[0]["changes"] == {"public_ip": ("203.0.113.10", ""), "state": ("running", "stopped")}
    assert proposals[1]["changes"] == {"public_ip": ("", "203.0.113.20")}

    result = import_aws(conn, "aws_extra_round2.csv")
    web = asset_by_instance(conn, WEB)
    assert (web["public_ip"], web["state"]) == ("", "stopped")
    assert asset_by_instance(conn, API)["public_ip"] == "203.0.113.20"

    row = conn.execute("SELECT before_json, after_json FROM audit WHERE batch_id=? AND asset_id=?",
                       (result["batch_id"], web["asset_id"])).fetchone()
    before, after = json.loads(row[0]), json.loads(row[1])
    assert (before["public_ip"], after["public_ip"]) == ("203.0.113.10", "")  # 변경 전·후가 이력에 남음


def test_35_old_format_file_keeps_extra_fields(conn):
    """케이스 35: 추가 정보 열이 없는 예전 형식 파일은 기존 값을 건드리지 않습니다. (결과: 동일)"""
    import_aws(conn, "aws_extra_round1.csv")
    proposals = classify(conn, "aws_extra_old_format.csv")
    assert [p["status"] for p in proposals] == [STATUS_SAME, STATUS_SAME]
    import_aws(conn, "aws_extra_old_format.csv")
    web = asset_by_instance(conn, WEB)
    assert (web["public_ip"], web["state"], web["security_group_ids"]) == \
        ("203.0.113.10", "running", "sg-0000000000000000a;sg-0000000000000000b")


def _excel(conn, text):
    proposals = importer.classify_excel(read_text(text), db.load_assets(conn))
    g = importer.group_by_status(proposals)
    decisions = register.plan_decisions("EXCEL", g[STATUS_NEW] + g[STATUS_CHANGE], [], g[STATUS_SAME])
    register.apply_batch(conn, "EXCEL", "inline.csv", len(proposals), decisions)
    return proposals


def test_36_register_cannot_change_extra_fields(conn):
    """케이스 36: 엑셀에 공인 IP·상태가 있어도 반영하지 않고, 이유를 참고로 보여 줍니다."""
    import_aws(conn, "aws_extra_round1.csv")
    aid = asset_by_instance(conn, WEB)["asset_id"]
    proposals = _excel(conn, f"asset_id,public_ip,state,department\n{aid},198.51.100.1,stopped,플랫폼팀\n")
    assert proposals[0]["status"] == STATUS_CHANGE
    assert set(proposals[0]["changes"]) == {"department"}
    assert "AWS에서만 바꿀 수 있어" in proposals[0]["note"]
    web = asset_by_instance(conn, WEB)
    assert (web["public_ip"], web["state"], web["department"]) == ("203.0.113.10", "running", "플랫폼팀")


def test_37_register_only_asset_gets_no_extra_fields(conn):
    """케이스 37: 아직 AWS에서 확인되지 않은 자산이라도 엑셀로는 추가 정보를 넣을 수 없습니다."""
    _excel(conn, "asset_id,name,private_ip,public_ip,state\nAS-001,app-11,10.0.9.10,198.51.100.2,running\n")
    a = db.asset_dict(conn, "AS-001")
    assert a["name"] == "app-11"
    assert (a["public_ip"], a["state"]) == ("", "")


def test_38_link_fills_extra_fields_from_aws(conn):
    """케이스 38: '확인 필요' 항목을 기존 자산에 연결하면 AWS 파일의 추가 정보가 함께 채워집니다."""
    _excel(conn, "asset_id,name,private_ip\nAS-001,web-11,10.0.1.110\n")  # Instance ID 없이 엑셀로만 등록
    proposals = classify(conn, "aws_extra_round1.csv")
    assert proposals[0]["status"] == STATUS_CHECK and proposals[0]["candidates"] == ["AS-001"]
    import_aws(conn, "aws_extra_round1.csv")  # 첫 번째 후보(AS-001)에 연결
    a = db.asset_dict(conn, "AS-001")
    assert (a["instance_id"], a["public_ip"], a["state"]) == (WEB, "203.0.113.10", "running")


def test_49_routine_and_notable_aws_changes(conn):
    """케이스 49: 관측 정보만 바뀐 서버(중지, 공인 IP 없어짐)는 '자동 갱신' 대상이고,
    공인 IP가 새로 생기거나 보안그룹이 바뀐 서버는 ⚠ 표시와 함께 사람이 보는 목록에 남습니다."""
    import_aws(conn, "aws_extra_round1.csv")
    web, api = classify(conn, "aws_extra_round2.csv")
    assert importer.is_routine_aws_change(web)          # running→stopped, 공인 IP 없어짐
    assert not importer.is_routine_aws_change(api)      # 공인 IP 생김
    assert api["note"].startswith("⚠ 공인 IP 생김")
    assert importer.notable_changes({"security_group_ids": ("sg-a", "sg-a;sg-b")}) == ["보안그룹 바뀜"]
    assert importer.notable_changes({"public_ip": ("203.0.113.1", "203.0.113.2")}) == ["공인 IP 바뀜"]


def test_50_name_or_ip_change_is_never_routine(after_v1):
    """케이스 50: 이름·사설 IP가 바뀌거나 처음 등록되는 서버는 자동 갱신 대상이 아닙니다.
    (서버 상태 등이 처음 채워지기만 하는 서버는 자동 갱신 대상)"""
    proposals, _ = importer.classify_aws(read_fixture("aws_round1.csv"), db.load_assets(after_v1))
    routine = {p["asset_id"] for p in proposals if importer.is_routine_aws_change(p)}
    assert routine == {"AS-001"}             # 상태·VPC·서브넷만 처음 채워짐
    assert proposals[1]["asset_id"] == "AS-002" and "private_ip" in proposals[1]["changes"]
