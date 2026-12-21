"""수집 스크립트 규칙 (케이스 45~48). 로드맵 2단계 D3.

실제 AWS에는 접속하지 않습니다. botocore의 Stubber로 "AWS가 이렇게 대답했다"는 가짜 응답을 넣어 확인합니다.
가짜 응답에는 예시 계정 번호와 가짜 ID, 문서 예시용 IP만 씁니다.
"""
import csv
import importlib.util
from datetime import datetime
from pathlib import Path

import boto3
import pytest
from botocore.stub import Stubber

from assetscope import db, importer, network, register
from assetscope.fields import STATUS_CHANGE, STATUS_NEW, STATUS_SAME

_spec = importlib.util.spec_from_file_location(
    "collect_ec2_csv", Path(__file__).resolve().parent.parent / "scripts" / "collect_ec2_csv.py")
collect_script = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(collect_script)

ACCOUNT, REGION, TS = "111122223333", "ap-northeast-2", "2026-12-21T00:00:00+00:00"

INSTANCES = {"Reservations": [{"Instances": [{
    "InstanceId": "i-00000000000000201", "PrivateIpAddress": "10.0.1.50", "PublicIpAddress": "203.0.113.60",
    "InstanceType": "t3.micro", "State": {"Name": "running"}, "VpcId": "vpc-demo", "SubnetId": "subnet-demo-a",
    "Tags": [{"Key": "Name", "Value": "practice-01"}],
    "SecurityGroups": [{"GroupId": "sg-0000000000000000f", "GroupName": "open-sg"},
                       {"GroupId": "sg-0000000000000000e", "GroupName": "default"}]}]}]}
SECURITY_GROUPS = {"SecurityGroups": [
    {"GroupId": "sg-0000000000000000f", "GroupName": "open-sg", "VpcId": "vpc-demo", "Description": "practice",
     "IpPermissions": [
         {"IpProtocol": "tcp", "FromPort": 22, "ToPort": 22,
          "IpRanges": [{"CidrIp": "0.0.0.0/0", "Description": "ssh anywhere"}, {"CidrIp": "10.0.0.0/8"}],
          "Ipv6Ranges": [{"CidrIpv6": "::/0"}]},
         {"IpProtocol": "-1", "UserIdGroupPairs": [{"GroupId": "sg-0000000000000000e"}]}]},
    {"GroupId": "sg-0000000000000000e", "GroupName": "default", "VpcId": "vpc-demo", "Description": "default",
     "IpPermissions": []}]}
ENIS = {"NetworkInterfaces": [{
    "NetworkInterfaceId": "eni-00000000000000201", "Attachment": {"InstanceId": "i-00000000000000201"},
    "Status": "in-use", "PrivateIpAddress": "10.0.1.50", "Association": {"PublicIp": "203.0.113.60"},
    "SubnetId": "subnet-demo-a", "VpcId": "vpc-demo", "Description": "",
    "Groups": [{"GroupId": "sg-0000000000000000f"}, {"GroupId": "sg-0000000000000000e"}]}]}
ADDRESSES = {"Addresses": [{"AllocationId": "eipalloc-00000000000000002", "PublicIp": "203.0.113.70"}]}


def stubbed_ec2(responses=None, fail_on=None):
    """가짜 응답을 넣은 EC2 조회 도구. (가짜 키라서 실제 AWS에는 접속할 수 없음)"""
    ec2 = boto3.client("ec2", region_name=REGION, aws_access_key_id="testing", aws_secret_access_key="testing")
    stub = Stubber(ec2)
    order = [("describe_instances", INSTANCES), ("describe_security_groups", SECURITY_GROUPS),
             ("describe_network_interfaces", ENIS), ("describe_addresses", ADDRESSES)]
    for op, resp in order:
        if op == fail_on:
            stub.add_client_error(op, service_error_code="UnauthorizedOperation", http_status_code=403)
            break
        stub.add_response(op, (responses or {}).get(op, resp))
    stub.activate()
    return ec2


def test_45_aws_answers_become_csv_rows():
    """케이스 45: AWS 응답을 4가지 행으로 바꿉니다. 규칙은 허용 대상 하나당 한 줄, '-1'은 all,
    규칙 없는 보안그룹은 빈 규칙 한 줄, 보안그룹 목록은 정렬해 ';'로 잇습니다."""
    result = collect_script.collect(stubbed_ec2(), ACCOUNT, REGION, TS)
    server = result["servers.csv"][0]
    assert (server["name"], server["public_ip"], server["state"]) == ("practice-01", "203.0.113.60", "running")
    assert server["security_group_ids"] == "sg-0000000000000000e;sg-0000000000000000f"

    rules = [(r["group_name"], r["protocol"], r["from_port"], r["source"], r["source_type"])
             for r in result["security_group_rules.csv"]]
    assert rules == [
        ("open-sg", "tcp", "22", "0.0.0.0/0", "ipv4"),
        ("open-sg", "tcp", "22", "10.0.0.0/8", "ipv4"),
        ("open-sg", "tcp", "22", "::/0", "ipv6"),
        ("open-sg", "all", "", "sg-0000000000000000e", "security_group"),
        ("default", "", "", "", ""),  # 규칙 없는 보안그룹
    ]
    assert result["network_interfaces.csv"][0]["public_ip"] == "203.0.113.60"
    assert result["elastic_ips.csv"][0]["instance_id"] == ""  # 어디에도 안 붙은 고정 IP


def test_46_output_files_can_be_imported(tmp_path, conn):
    """케이스 46: 폴더 하나에 CSV 4개가 생기고, 앱이 그대로 읽어 반영할 수 있습니다."""
    result = collect_script.collect(stubbed_ec2(), ACCOUNT, REGION, TS)
    folder = collect_script.write_outputs(result, tmp_path, datetime(2026, 12, 21, 23, 0, 0))
    assert folder.name == "aws_collect_20261221_230000"
    assert sorted(p.name for p in folder.iterdir()) == sorted(collect_script.FILES)

    read = {p.name: importer.read_upload(p.read_bytes(), p.name) for p in folder.iterdir()}
    server = read.pop("servers.csv")
    files = [(network.detect_kind(df), df) for df in read.values()]
    assert sorted(k for k, _ in files) == ["elastic_ips", "network_interfaces", "security_group_rules"]
    proposals, not_seen = importer.classify_aws(server, db.load_assets(conn))
    g = importer.group_by_status(proposals)
    decisions = register.plan_decisions("AWS", g[STATUS_NEW] + g[STATUS_CHANGE], [], g[STATUS_SAME])
    out = register.apply_batch(conn, "AWS", folder.name, len(server), decisions, not_seen,
                               network={"files": files, "scopes": {(ACCOUNT, REGION)}})
    assert out["applied"] == 1
    assert out["network_counts"] == {"security_groups": 2, "security_group_rules": 4,
                                     "network_interfaces": 1, "elastic_ips": 1}


def test_47_failure_leaves_no_files(tmp_path, monkeypatch):
    """케이스 47: AWS 조회가 중간에 거부되거나 파일 쓰기가 실패하면 결과 폴더를 남기지 않습니다."""
    class FakeSession:  # aws login 대신 쓰는 가짜 로그인
        def __init__(self, **kwargs):
            pass

        def client(self, name):
            if name == "sts":
                sts = boto3.client("sts", region_name=REGION, aws_access_key_id="testing",
                                   aws_secret_access_key="testing")
                s = Stubber(sts)
                s.add_response("get_caller_identity", {"Account": ACCOUNT})
                s.activate()
                return sts
            return stubbed_ec2(fail_on="describe_network_interfaces")

    monkeypatch.setattr(collect_script.boto3, "Session", FakeSession)
    monkeypatch.setattr(collect_script, "DATA_DIR", tmp_path)
    with pytest.raises(SystemExit):
        collect_script.main()
    assert list(tmp_path.iterdir()) == []

    result = collect_script.collect(stubbed_ec2(), ACCOUNT, REGION, TS)
    del result["elastic_ips.csv"]  # 마지막 파일을 쓰다가 실패하는 상황
    with pytest.raises(KeyError):
        collect_script.write_outputs(result, tmp_path, datetime(2026, 12, 21, 23, 0, 0))
    assert list(tmp_path.iterdir()) == []  # 반쯤 쓴 임시 폴더도 지움


def test_48_empty_account_still_writes_headers(tmp_path):
    """케이스 48: 서버가 0대여도 4개 파일을 머리글과 함께 만들어, 앱이 '이 리전은 비어 있음'을 알 수 있게 합니다."""
    ec2 = stubbed_ec2({"describe_instances": {"Reservations": []},
                       "describe_security_groups": {"SecurityGroups": [SECURITY_GROUPS["SecurityGroups"][1]]},
                       "describe_network_interfaces": {"NetworkInterfaces": []},
                       "describe_addresses": {"Addresses": []}})
    folder = collect_script.write_outputs(collect_script.collect(ec2, ACCOUNT, REGION, TS), tmp_path,
                                          datetime(2026, 12, 21, 23, 0, 0))
    with (folder / "servers.csv").open(encoding="utf-8-sig") as f:
        assert list(csv.reader(f)) == [collect_script.FILES["servers.csv"]]
    assert network.scopes_of(importer.read_upload((folder / "security_group_rules.csv").read_bytes(), "x.csv")) \
        == {(ACCOUNT, REGION)}
