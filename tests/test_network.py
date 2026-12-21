"""네트워크 정보 저장 규칙 (케이스 39~44). 로드맵 2단계 D2.

- 보안그룹·규칙, 네트워크 카드(ENI), 고정 IP는 "가장 최근 수집 결과"만 보관
- 새로 가져오면 그 계정+리전 범위만 통째로 교체, 다른 리전은 그대로
- 서버에 안 붙은 보안그룹(규칙이 없는 보안그룹 포함)도 저장
- 건수는 가져오기 기록에 남김, 오류가 나면 서버 반영까지 전부 취소

테스트 파일: net_*_round1 → net_*_round2 (서버 파일은 aws_extra_round1 → aws_extra_round2)
round1의 보안그룹 규칙 파일에만 도쿄 리전(ap-northeast-1) 보안그룹이 하나 있습니다.
"""
import json

import pytest
from conftest import read_fixture, read_text

from assetscope import db, importer, network, register
from assetscope.fields import STATUS_CHANGE, STATUS_CHECK, STATUS_NEW, STATUS_SAME

SEOUL = ("111122223333", "ap-northeast-2")
TOKYO = ("111122223333", "ap-northeast-1")


def import_aws_with_network(conn, server_file, network_files):
    """서버 파일과 네트워크 파일을 함께 올려 한 번에 반영합니다. (앱에서 여러 파일을 함께 올린 것과 같음)
    교체 범위는 함께 올린 모든 파일에 나온 계정+리전입니다."""
    server = read_fixture(server_file)
    files = [(network.detect_kind(df), df) for df in (read_fixture(n) for n in network_files)]
    scopes = network.scopes_of(server).union(*(network.scopes_of(df) for _, df in files))
    proposals, not_seen = importer.classify_aws(server, db.load_assets(conn))
    g = importer.group_by_status(proposals)
    decisions = register.plan_decisions("AWS", g[STATUS_NEW] + g[STATUS_CHANGE], [], g[STATUS_SAME])
    return register.apply_batch(conn, "AWS", server_file, len(server), decisions, not_seen,
                                network={"files": files, "scopes": scopes})


ROUND1 = ["net_sg_rules_round1.csv", "net_eni_round1.csv", "net_eip_round1.csv"]
ROUND2 = ["net_sg_rules_round2.csv", "net_eni_round2.csv", "net_eip_round2.csv"]


def count(conn, table, scope=None):
    if scope is None:
        return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
    return conn.execute(f"SELECT COUNT(*) FROM {table} WHERE aws_account_id=? AND region=?", scope).fetchone()[0]


def test_39_file_kind_and_summary(conn):
    """케이스 39: 열 이름으로 파일 종류를 알아내고, 반영 전에 건수를 요약합니다. 서버 파일은 네트워크 파일이 아닙니다."""
    sg = read_fixture("net_sg_rules_round1.csv")
    assert network.detect_kind(sg) == "security_group_rules"
    assert network.summarize("security_group_rules", sg) == {"security_groups": 4, "security_group_rules": 4}
    assert network.detect_kind(read_fixture("net_eni_round1.csv")) == "network_interfaces"
    assert network.detect_kind(read_fixture("net_eip_round2.csv")) == "elastic_ips"  # 빈 파일도 열 이름으로 알아냄
    assert network.detect_kind(read_fixture("aws_extra_round1.csv")) is None


def test_40_network_tables_are_saved_and_counted(conn):
    """케이스 40: 서버와 함께 네트워크 정보가 저장되고, 건수가 가져오기 기록에 남습니다."""
    result = import_aws_with_network(conn, "aws_extra_round1.csv", ROUND1)
    assert result["applied"] == 2  # 서버 2대 신규
    expected = {"security_groups": 4, "security_group_rules": 4, "network_interfaces": 2, "elastic_ips": 1}
    assert result["network_counts"] == expected
    stored = conn.execute("SELECT network_counts FROM import_batches WHERE id=?", (result["batch_id"],)).fetchone()[0]
    assert json.loads(stored) == expected
    assert {k: count(conn, k) for k in expected} == expected
    eni = conn.execute("SELECT * FROM network_interfaces WHERE eni_id='eni-00000000000000102'").fetchone()
    assert eni["security_group_ids"] == "sg-0000000000000000a;sg-0000000000000000b"
    assert eni["batch_id"] == result["batch_id"]


def test_41_new_import_replaces_only_its_scope(conn):
    """케이스 41: 다음 수집은 서울 범위만 통째로 교체합니다. 사라진 규칙·ENI·고정 IP는 없어지고,
    이번 파일에 없는 도쿄 리전 보안그룹은 그대로 남습니다. 행이 0개인 파일(고정 IP)도 그 범위를 비웁니다."""
    import_aws_with_network(conn, "aws_extra_round1.csv", ROUND1)
    result = import_aws_with_network(conn, "aws_extra_round2.csv", ROUND2)
    assert result["network_counts"] == {"security_groups": 3, "security_group_rules": 2,
                                        "network_interfaces": 1, "elastic_ips": 0}
    assert count(conn, "security_group_rules", SEOUL) == 2      # 22번 포트 규칙이 사라짐
    assert count(conn, "network_interfaces", SEOUL) == 1
    assert count(conn, "elastic_ips", SEOUL) == 0
    assert count(conn, "security_groups", TOKYO) == 1           # 다른 리전은 그대로
    assert count(conn, "security_group_rules", TOKYO) == 1
    ports = {r[0] for r in conn.execute("SELECT from_port FROM security_group_rules WHERE region=?", (SEOUL[1],))}
    assert ports == {"443", "3306"}


def test_42_unattached_group_without_rules_is_kept(conn):
    """케이스 42: 어떤 서버에도 안 붙고 인바운드 규칙도 없는 보안그룹도 저장되고, 규칙 보기 표에 한 줄로 나옵니다."""
    import_aws_with_network(conn, "aws_extra_round1.csv", ROUND1)
    view = network.load_security_group_rules(conn)
    unused = view[view["group_id"] == "sg-0000000000000000c"]
    assert len(unused) == 1
    assert unused.iloc[0]["group_name"] == "unused-sg"
    assert unused.iloc[0]["protocol"] == ""  # 규칙 없음
    assert len(view) == 5  # 규칙 4줄 + 규칙 없는 보안그룹 1줄


def test_43_error_in_network_file_cancels_everything(conn, tmp_path):
    """케이스 43: 네트워크 파일에 오류(같은 ENI가 두 번)가 있으면 서버 반영까지 전부 취소됩니다."""
    bad = tmp_path / "net_eni_bad.csv"
    rows = (read_fixture("net_eni_round1.csv").to_csv(index=False).strip().splitlines())
    bad.write_text("\n".join(rows + [rows[1]]) + "\n", encoding="utf-8")
    server = read_fixture("aws_extra_round1.csv")
    proposals, not_seen = importer.classify_aws(server, db.load_assets(conn))
    decisions = register.plan_decisions("AWS", proposals, [], [])
    eni = importer.read_upload(bad.read_bytes(), bad.name)
    with pytest.raises(ValueError, match="같은 ID"):
        register.apply_batch(conn, "AWS", "aws_extra_round1.csv", len(server), decisions, not_seen,
                             network={"files": [("network_interfaces", eni)], "scopes": {SEOUL}})
    assert count(conn, "assets") == 0
    assert count(conn, "import_batches") == 0
    assert count(conn, "network_interfaces") == 0


def test_44_file_checks(conn):
    """케이스 44: 필요한 열이 없거나, 꼭 있어야 할 칸이 비었거나, 교체 범위 밖의 리전이 섞이면 반영하지 않습니다."""
    sg = read_fixture("net_sg_rules_round1.csv")
    with pytest.raises(ValueError, match="필요한 열"):
        network.validate("security_group_rules", sg.drop(columns=["group_name"]))
    blank = sg.copy()
    blank.loc[0, "group_id"] = ""
    with pytest.raises(ValueError, match="2번 줄"):
        network.validate("security_group_rules", blank)
    with pytest.raises(ValueError, match="범위 밖"):
        with db.transaction(conn):
            network.replace_scope(conn, "security_group_rules", sg, {SEOUL}, None, db.now_iso())
    assert count(conn, "security_groups") == 0


def test_51_uploaded_files_are_sorted_by_kind():
    """케이스 51: 함께 올린 파일을 서버·네트워크로 나누고, 교체 범위는 모든 파일의 계정+리전입니다.
    서버 파일이 두 개이거나 같은 종류가 겹치거나 알 수 없는 파일이면 거부합니다."""
    named = [(n, read_fixture(n)) for n in ["aws_extra_round2.csv"] + ROUND2]
    server, files, scopes = network.sort_aws_files(named)
    assert server[0] == "aws_extra_round2.csv"
    assert sorted(k for k, _, _ in files) == ["elastic_ips", "network_interfaces", "security_group_rules"]
    assert scopes == {SEOUL}  # 고정 IP 파일은 비어 있어도, 다른 파일에서 범위를 알아냄
    with pytest.raises(ValueError, match="서버 파일이 두 개"):
        network.sort_aws_files(named + [("copy.csv", named[0][1])])
    with pytest.raises(ValueError, match="두 개입니다"):
        network.sort_aws_files(named + [("copy.csv", named[1][1])])
    with pytest.raises(ValueError, match="서버 파일도 네트워크 파일도"):
        network.sort_aws_files([("memo.csv", read_text("title,memo\nnote,hello\n"))])
