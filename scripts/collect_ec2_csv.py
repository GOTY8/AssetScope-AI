"""AssetScope AI: AWS 조회 전용 수집 → CSV 4개. (로드맵 2단계 D3)

실행(프로젝트 폴더에서): .\\.venv\\Scripts\\python.exe scripts\\collect_ec2_csv.py
결과 폴더: data\\aws_collect_날짜_시각\\ 안에 CSV 4개
  servers.csv               서버(EC2) — 자산대장과 비교해 사람이 골라 반영
  security_group_rules.csv  보안그룹 인바운드 규칙 (규칙 하나당 한 줄, 규칙 없는 보안그룹도 한 줄)
  network_interfaces.csv    네트워크 카드(ENI)
  elastic_ips.csv           고정 공인 IP(탄력적 IP)
→ 앱의 '데이터 가져오기 > AWS 수집 CSV'에서 4개를 함께 올립니다.

- 쓰는 권한: ec2:DescribeInstances, DescribeSecurityGroups, DescribeNetworkInterfaces, DescribeAddresses (모두 조회만)
- AWS에서 모두 읽은 뒤에만 파일을 만듭니다. 중간에 실패하면 결과 폴더를 남기지 않습니다.
"""
import csv
import shutil
from datetime import datetime, timezone
from pathlib import Path

import boto3
from botocore.exceptions import BotoCoreError, ClientError, ProfileNotFound

PROFILE = "assetscope"
REGION = "ap-northeast-2"
DATA_DIR = Path(__file__).resolve().parent.parent / "data"

# 파일 이름과 열 순서. 열 이름은 assetscope/importer.py, assetscope/network.py가 읽는 이름과 같아야 합니다.
FILES = {
    "servers.csv": ["aws_account_id", "region", "resource_type", "instance_id", "name", "private_ip",
                    "public_ip", "instance_type", "state", "vpc_id", "subnet_id", "security_group_ids",
                    "collected_at_utc"],
    "security_group_rules.csv": ["aws_account_id", "region", "group_id", "group_name", "vpc_id",
                                 "group_description", "protocol", "from_port", "to_port", "source",
                                 "source_type", "rule_description"],
    "network_interfaces.csv": ["aws_account_id", "region", "eni_id", "instance_id", "status", "private_ip",
                               "public_ip", "subnet_id", "vpc_id", "security_group_ids", "description"],
    "elastic_ips.csv": ["aws_account_id", "region", "allocation_id", "public_ip", "instance_id", "eni_id",
                        "private_ip"],
}


def _pages(ec2, operation, key):
    """여러 페이지로 나뉘어 오는 결과를 한 목록으로 모읍니다."""
    for page in ec2.get_paginator(operation).paginate():
        yield from page.get(key, [])


def _port(value):
    return "" if value is None else str(value)


def collect_servers(ec2, account_id, region, timestamp):
    rows = []
    for page in ec2.get_paginator("describe_instances").paginate():
        for reservation in page.get("Reservations", []):
            for instance in reservation.get("Instances", []):
                tags = {t["Key"]: t["Value"] for t in instance.get("Tags", [])}
                rows.append({
                    "aws_account_id": account_id, "region": region, "resource_type": "AWS::EC2::Instance",
                    "instance_id": instance["InstanceId"], "name": tags.get("Name", ""),
                    "private_ip": instance.get("PrivateIpAddress", ""),
                    "public_ip": instance.get("PublicIpAddress", ""),
                    "instance_type": instance.get("InstanceType", ""),
                    "state": instance.get("State", {}).get("Name", ""),
                    "vpc_id": instance.get("VpcId", ""), "subnet_id": instance.get("SubnetId", ""),
                    "security_group_ids": ";".join(sorted(g["GroupId"] for g in instance.get("SecurityGroups", []))),
                    "collected_at_utc": timestamp,
                })
    return rows


def collect_security_group_rules(ec2, account_id, region):
    """인바운드 규칙을 '허용 대상 하나당 한 줄'로 펼칩니다. 규칙이 없는 보안그룹은 규칙 칸을 비운 한 줄."""
    rows = []
    for sg in _pages(ec2, "describe_security_groups", "SecurityGroups"):
        base = {"aws_account_id": account_id, "region": region, "group_id": sg["GroupId"],
                "group_name": sg.get("GroupName", ""), "vpc_id": sg.get("VpcId", ""),
                "group_description": sg.get("Description", "")}
        rules = []
        for perm in sg.get("IpPermissions", []):
            protocol = perm.get("IpProtocol", "")
            rule = {"protocol": "all" if protocol == "-1" else protocol,
                    "from_port": _port(perm.get("FromPort")), "to_port": _port(perm.get("ToPort"))}
            sources = (
                [(r["CidrIp"], "ipv4", r.get("Description", "")) for r in perm.get("IpRanges", [])]
                + [(r["CidrIpv6"], "ipv6", r.get("Description", "")) for r in perm.get("Ipv6Ranges", [])]
                + [(r["GroupId"], "security_group", r.get("Description", "")) for r in perm.get("UserIdGroupPairs", [])]
                + [(r["PrefixListId"], "prefix_list", r.get("Description", "")) for r in perm.get("PrefixListIds", [])]
            )
            for source, source_type, desc in sources:
                rules.append({**base, **rule, "source": source, "source_type": source_type, "rule_description": desc})
        if not rules:
            rules.append({**base, "protocol": "", "from_port": "", "to_port": "", "source": "",
                          "source_type": "", "rule_description": ""})
        rows.extend(rules)
    return rows


def collect_network_interfaces(ec2, account_id, region):
    rows = []
    for eni in _pages(ec2, "describe_network_interfaces", "NetworkInterfaces"):
        rows.append({
            "aws_account_id": account_id, "region": region, "eni_id": eni["NetworkInterfaceId"],
            "instance_id": eni.get("Attachment", {}).get("InstanceId", ""), "status": eni.get("Status", ""),
            "private_ip": eni.get("PrivateIpAddress", ""),
            "public_ip": eni.get("Association", {}).get("PublicIp", ""),
            "subnet_id": eni.get("SubnetId", ""), "vpc_id": eni.get("VpcId", ""),
            "security_group_ids": ";".join(sorted(g["GroupId"] for g in eni.get("Groups", []))),
            "description": eni.get("Description", ""),
        })
    return rows


def collect_elastic_ips(ec2, account_id, region):
    rows = []
    for addr in ec2.describe_addresses().get("Addresses", []):  # 페이지 나눔이 없는 조회
        rows.append({
            "aws_account_id": account_id, "region": region, "allocation_id": addr.get("AllocationId", ""),
            "public_ip": addr.get("PublicIp", ""), "instance_id": addr.get("InstanceId", ""),
            "eni_id": addr.get("NetworkInterfaceId", ""), "private_ip": addr.get("PrivateIpAddress", ""),
        })
    return rows


def collect(ec2, account_id, region, timestamp):
    """AWS에서 4가지를 모두 읽어 {파일 이름: 행 목록}으로 돌려줍니다. (파일은 만들지 않음)"""
    return {
        "servers.csv": collect_servers(ec2, account_id, region, timestamp),
        "security_group_rules.csv": collect_security_group_rules(ec2, account_id, region),
        "network_interfaces.csv": collect_network_interfaces(ec2, account_id, region),
        "elastic_ips.csv": collect_elastic_ips(ec2, account_id, region),
    }


def write_outputs(result, base_dir, now):
    """임시 폴더에 4개를 모두 쓴 뒤 최종 이름으로 바꿉니다. 쓰다가 실패하면 임시 폴더를 지웁니다."""
    final = Path(base_dir) / f"aws_collect_{now.strftime('%Y%m%d_%H%M%S')}"
    temp = final.with_name(final.name + ".tmp")
    if final.exists():
        raise FileExistsError(f"같은 이름의 결과 폴더가 이미 있습니다: {final}")
    temp.mkdir(parents=True, exist_ok=False)
    try:
        for name, fields in FILES.items():
            with (temp / name).open("w", newline="", encoding="utf-8-sig") as f:
                writer = csv.DictWriter(f, fieldnames=fields)
                writer.writeheader()
                writer.writerows(result[name])
        temp.rename(final)
    except BaseException:
        shutil.rmtree(temp, ignore_errors=True)
        raise
    return final


def main():
    try:
        session = boto3.Session(profile_name=PROFILE, region_name=REGION)
        account_id = session.client("sts").get_caller_identity()["Account"]
        now = datetime.now(timezone.utc)
        result = collect(session.client("ec2"), account_id, REGION, now.isoformat(timespec="seconds"))
        folder = write_outputs(result, DATA_DIR, now.astimezone())  # 폴더 이름은 PC의 현지 시각
    except (ClientError, BotoCoreError, ProfileNotFound, OSError) as error:
        print(f"AWS 수집 또는 CSV 저장 실패 (결과 폴더를 만들지 않음): {error}")
        raise SystemExit(1)
    print(f"AWS 리전: {REGION}")
    print(f"서버: {len(result['servers.csv'])}대")
    groups = {r["group_id"] for r in result["security_group_rules.csv"]}
    rules = sum(1 for r in result["security_group_rules.csv"] if r["source"])
    print(f"보안그룹: {len(groups)}개 (인바운드 규칙 {rules}줄)")
    print(f"네트워크 카드: {len(result['network_interfaces.csv'])}개")
    print(f"고정 IP: {len(result['elastic_ips.csv'])}개")
    print(f"저장 위치: {folder}")


if __name__ == "__main__":
    main()
