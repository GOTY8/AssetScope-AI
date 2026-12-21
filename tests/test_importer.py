"""파일 읽기와 분류 규칙 테스트 (설계 문서 케이스 1~15).

분류만 확인하므로, 이 파일의 테스트는 비교 결과를 볼 뿐 DB를 바꾸지 않습니다.
(DB가 미리 채워져 있어야 하는 테스트는 conftest.py의 after_v1 등을 사용)
"""
import pytest

from assetscope import db, importer
from assetscope.fields import STATUS_CHANGE, STATUS_CHECK, STATUS_NEW, STATUS_SAME

from conftest import by_asset, read_fixture, read_text

AWS_HEADER = "aws_account_id,region,resource_type,instance_id,name,private_ip"
SEOUL = "111122223333,ap-northeast-2,AWS::EC2::Instance"


# ================================================================ A. 파일 읽기
def test_01_korean_headers_are_recognized():
    """케이스 1: 한글 머리글을 영문 항목 이름으로 알아봅니다."""
    df = read_text("자산ID,서버명,IP,담당부서,담당자,중요도\nAS-001,web-01,10.0.1.10,서비스운영,담당자A,High\n")
    assert list(df.columns) == ["asset_id", "name", "private_ip", "department", "owner", "criticality"]
    assert df.loc[0, "department"] == "서비스운영"


def test_02_cp949_csv_is_readable():
    """케이스 2: 한국어 윈도우 엑셀에서 저장한 CSV(cp949)도 글자가 깨지지 않고 읽힙니다."""
    df = read_text("자산ID,서버명,담당부서\nAS-001,web-01,서비스운영\n", encoding="cp949")
    assert df.loc[0, "asset_id"] == "AS-001"
    assert df.loc[0, "department"] == "서비스운영"


def test_03_blank_rows_ignored_and_spaces_trimmed():
    """케이스 3: 완전히 빈 줄은 무시하고, 칸의 앞뒤 공백은 지웁니다."""
    df = read_text("asset_id,name,private_ip\n AS-001 ,  web-01 ,10.0.1.10\n,,\nAS-002,api-01,10.0.1.20\n")
    assert len(df) == 2
    assert df.loc[0, "asset_id"] == "AS-001"
    assert df.loc[0, "name"] == "web-01"


# ================================================================ B. 분류 규칙: 엑셀 자산대장
def test_04_first_register_into_empty_db_is_all_new(conn):
    """케이스 4: 빈 DB에 처음 등록하면 6줄 모두 '신규'."""
    proposals = importer.classify_excel(read_fixture("register_v1.csv"), db.load_assets(conn))
    assert by_asset(proposals) == {f"AS-00{i}": STATUS_NEW for i in range(1, 7)}


def test_05_second_register_change_same_new(after_round1):
    """케이스 5: 두 번째 자산대장은 바뀐 줄 '변경', 같은 줄 '동일', 새 자산 '신규'."""
    proposals = importer.classify_excel(read_fixture("register_v2.csv"), db.load_assets(after_round1))
    assert by_asset(proposals) == {
        "AS-001": STATUS_CHANGE,  # 담당 부서 변경
        "AS-002": STATUS_SAME,    # 이름·IP 변경 시도는 AWS 우선이라 무시 (케이스 16)
        "AS-003": STATUS_SAME,    # 빈 칸은 무시 (케이스 19)
        "AS-004": STATUS_SAME,
        "AS-005": STATUS_SAME,    # 옛 Instance ID는 무시 (케이스 17)
        "AS-006": STATUS_CHANGE,  # AWS 미확인 자산이라 IP·중요도 변경 (케이스 18)
        "AS-008": STATUS_NEW,
    }
    as001 = next(p for p in proposals if p["asset_id"] == "AS-001")
    assert as001["changes"] == {"department": ("서비스운영", "플랫폼운영")}


def test_06_duplicates_in_file_need_check(conn):
    """케이스 6: 파일 안에 같은 자산 ID 또는 같은 Instance ID가 두 번 있으면 '확인 필요'."""
    df = read_text(
        "asset_id,aws_account_id,region,resource_type,instance_id,name\n"
        f"AS-001,{SEOUL},i-00000000000000001,web-01\n"
        f"AS-001,{SEOUL},i-00000000000000002,web-01-copy\n"     # 자산 ID 중복
        f"AS-010,{SEOUL},i-00000000000000010,app-10\n"
        f"AS-011,{SEOUL},i-00000000000000010,app-11\n"          # Instance ID 중복
        f"AS-012,{SEOUL},i-00000000000000012,app-12\n"          # 정상
    )
    statuses = [p["status"] for p in importer.classify_excel(df, db.load_assets(conn))]
    assert statuses == [STATUS_CHECK, STATUS_CHECK, STATUS_CHECK, STATUS_CHECK, STATUS_NEW]


def test_07_row_without_name_and_instance_needs_check(conn):
    """케이스 7: 서버 이름과 Instance ID가 모두 빈 줄은 '확인 필요'."""
    df = read_text("asset_id,name,instance_id,department\nAS-010,,,개발\n")
    [p] = importer.classify_excel(df, db.load_assets(conn))
    assert p["status"] == STATUS_CHECK
    assert "모두 비어" in p["note"]


def test_08_new_asset_id_with_registered_instance_needs_check(after_v1):
    """케이스 8: 처음 보는 자산 ID인데 Instance ID가 이미 다른 자산(AS-001)에 있으면 '확인 필요'."""
    df = read_text(
        "asset_id,aws_account_id,region,resource_type,instance_id,name\n"
        f"AS-100,{SEOUL},i-00000000000000001,web-01-dup\n"
    )
    [p] = importer.classify_excel(df, db.load_assets(after_v1))
    assert p["status"] == STATUS_CHECK
    assert p["candidates"] == ["AS-001"]


def test_09_conflicting_identity_needs_check_and_is_not_applied(after_v1):
    """케이스 9: 등록된 식별 정보(Instance ID)와 다른 값이 오면 '확인 필요'이고 그 값은 반영 대상이 아님."""
    df = read_text(
        "asset_id,aws_account_id,region,resource_type,instance_id,name\n"
        f"AS-004,{SEOUL},i-00000000000000444,batch-01\n"
    )
    [p] = importer.classify_excel(df, db.load_assets(after_v1))
    assert p["status"] == STATUS_CHECK
    assert "Instance ID" in p["note"] and "반영하지 않음" in p["note"]
    assert "instance_id" not in p["changes"]


def test_10_excel_without_key_columns_is_rejected(conn):
    """케이스 10: 자산 ID·Instance ID·서버 이름 열이 모두 없으면 오류로 알려 줍니다."""
    df = read_text("owner,department\n담당자A,개발\n")
    with pytest.raises(ValueError, match="하나 이상의 열이 필요"):
        importer.classify_excel(df, db.load_assets(conn))


# ================================================================ C. 분류 규칙: AWS CSV
def test_11_aws_round1_classification(after_v1):
    """케이스 11: 1회차 수집은 변경 2, 확인 필요 2, 신규 1. 안 보임 후보는 AS-004, AS-005.
    (2단계 D1부터 AS-001도 "변경": 서버 상태·VPC·서브넷이 처음 채워지기 때문. 이름·IP는 같음)"""
    proposals, not_seen = importer.classify_aws(read_fixture("aws_round1.csv"), db.load_assets(after_v1))
    assert [p["status"] for p in proposals] == [STATUS_CHANGE, STATUS_CHANGE, STATUS_CHECK, STATUS_CHECK, STATUS_NEW]
    assert proposals[0]["asset_id"] == "AS-001"
    assert proposals[0]["changes"] == {"state": ("", "running"), "vpc_id": ("", "vpc-demo"), "subnet_id": ("", "subnet-demo")}
    assert proposals[1]["asset_id"] == "AS-002"
    assert proposals[1]["changes"]["private_ip"] == ("10.0.1.20", "10.0.1.21")
    assert proposals[4]["new_values"]["name"] == "batch-02"
    assert sorted(a["asset_id"] for a in not_seen) == ["AS-004", "AS-005"]


def test_12_aws_check_candidates_and_reasons(after_v1):
    """케이스 12: '확인 필요'는 후보 자산과 사유를 함께 보여 줍니다.
    db-01 → Instance ID 없이 등록된 AS-003 / legacy-01 → Instance ID가 다른 AS-005(서버 교체?)"""
    proposals, _ = importer.classify_aws(read_fixture("aws_round1.csv"), db.load_assets(after_v1))
    db01, legacy01 = [p for p in proposals if p["status"] == STATUS_CHECK]
    assert db01["candidates"] == ["AS-003"]
    assert "Instance ID 없음" in db01["note"]
    assert legacy01["candidates"] == ["AS-005"]
    assert "서버 교체" in legacy01["note"]


def test_13_aws_blank_or_duplicate_instance_needs_check(conn):
    """케이스 13: Instance ID가 빈 줄, 파일 안에서 Instance ID가 겹치는 줄은 '확인 필요'."""
    df = read_text(
        f"{AWS_HEADER}\n"
        f"{SEOUL},,no-id,10.0.9.1\n"
        f"{SEOUL},i-00000000000000020,dup-a,10.0.9.2\n"
        f"{SEOUL},i-00000000000000020,dup-b,10.0.9.3\n"
        f"{SEOUL},i-00000000000000021,ok,10.0.9.4\n"
    )
    proposals, _ = importer.classify_aws(df, db.load_assets(conn))
    assert [p["status"] for p in proposals] == [STATUS_CHECK, STATUS_CHECK, STATUS_CHECK, STATUS_NEW]
    assert "비어" in proposals[0]["note"]
    assert "여러 번" in proposals[1]["note"]


def test_14_aws_without_required_columns_is_rejected(conn):
    """케이스 14: 필수 열(여기서는 private_ip)이 없으면 오류로 알려 줍니다."""
    df = read_text(f"aws_account_id,region,resource_type,instance_id,name\n{SEOUL},i-00000000000000001,web-01\n")
    with pytest.raises(ValueError, match="private_ip"):
        importer.classify_aws(df, db.load_assets(conn))


def test_15_same_name_in_other_region_is_not_a_candidate(after_v1):
    """케이스 15: 이름이 같아도 다른 리전의 자산(도쿄의 AS-006 tokyo-01)은 후보로 잡지 않고 '신규'."""
    df = read_text(f"{AWS_HEADER}\n{SEOUL},i-00000000000000030,tokyo-01,10.0.9.30\n")
    [p], _ = importer.classify_aws(df, db.load_assets(after_v1))
    assert p["status"] == STATUS_NEW
    assert p["candidates"] == []
