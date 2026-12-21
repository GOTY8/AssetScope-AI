"""AssetScope AI: read-only EC2 inventory collection to CSV.

실행(프로젝트 폴더에서): .\\.venv\\Scripts\\python.exe scripts\\collect_ec2_csv.py
결과 파일: data\\aws_ec2_inventory.csv → 앱의 '데이터 가져오기 > AWS 수집 CSV'로 올립니다.
"""
import csv
from datetime import datetime, timezone
from pathlib import Path

import boto3
from botocore.exceptions import BotoCoreError, ClientError, ProfileNotFound

PROFILE = "assetscope"
REGION = "ap-northeast-2"
OUTPUT = Path(__file__).resolve().parent.parent / "data" / "aws_ec2_inventory.csv"
FIELDS = ["aws_account_id", "region", "resource_type", "instance_id", "name", "private_ip", "public_ip", "instance_type", "state", "vpc_id", "subnet_id", "collected_at_utc"]


def collect():
    session = boto3.Session(profile_name=PROFILE, region_name=REGION)
    account_id = session.client("sts").get_caller_identity()["Account"]
    ec2 = session.client("ec2")
    timestamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    rows = []
    for page in ec2.get_paginator("describe_instances").paginate():
        for reservation in page.get("Reservations", []):
            for instance in reservation.get("Instances", []):
                tags = {t["Key"]: t["Value"] for t in instance.get("Tags", [])}
                rows.append({
                    "aws_account_id": account_id,
                    "region": REGION,
                    "resource_type": "AWS::EC2::Instance",
                    "instance_id": instance["InstanceId"],
                    "name": tags.get("Name", ""),
                    "private_ip": instance.get("PrivateIpAddress", ""),
                    "public_ip": instance.get("PublicIpAddress", ""),
                    "instance_type": instance.get("InstanceType", ""),
                    "state": instance.get("State", {}).get("Name", ""),
                    "vpc_id": instance.get("VpcId", ""),
                    "subnet_id": instance.get("SubnetId", ""),
                    "collected_at_utc": timestamp,
                })
    return rows


def main():
    try:
        rows = collect()
        # Write only after a successful AWS read; do not overwrite on API failure.
        OUTPUT.parent.mkdir(parents=True, exist_ok=True)
        with OUTPUT.open("w", newline="", encoding="utf-8-sig") as f:
            writer = csv.DictWriter(f, fieldnames=FIELDS)
            writer.writeheader()
            writer.writerows(rows)
        print(f"AWS Region: {REGION}")
        print("EC2 inventory collection completed.")
        print(f"Found instances: {len(rows)}")
        print(f"CSV saved: {OUTPUT}")
    except (ClientError, BotoCoreError, ProfileNotFound, OSError) as error:
        print(f"AWS collection or CSV save failed: {error}")
        raise SystemExit(1)


if __name__ == "__main__":
    main()
