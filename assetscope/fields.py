"""자산대장에서 쓰는 항목 이름, 화면 표시 이름, 상태 값 같은 공통 상수."""

SCOPE = ["aws_account_id", "region", "resource_type"]
IDENTITY = SCOPE + ["instance_id"]
TECH = ["name", "private_ip"]  # AWS 우선 정보 (파일의 빈 칸은 무시)
# AWS 우선 서버 추가 정보 (로드맵 2단계 D1). 엑셀로는 바꿀 수 없음.
# AWS 파일에 그 열이 있으면 빈 칸도 "없음"으로 반영하고, 열 자체가 없으면(예전 형식) 기존 값을 그대로 둠
AWS_EXTRA = ["state", "vpc_id", "subnet_id", "public_ip", "security_group_ids"]
MGMT = ["department", "owner", "service_name", "criticality",
        "software", "software_version", "lifecycle_status"]  # 엑셀/사람이 관리하는 정보
ASSET_FIELDS = ["asset_id"] + IDENTITY + TECH + AWS_EXTRA + MGMT
AWS_REQUIRED = IDENTITY + TECH

LABELS = {
    "asset_id": "자산 ID", "aws_account_id": "AWS 계정", "region": "리전",
    "resource_type": "리소스 유형", "instance_id": "Instance ID", "name": "서버 이름",
    "private_ip": "IP", "state": "서버 상태", "vpc_id": "VPC", "subnet_id": "서브넷",
    "public_ip": "공인 IP", "security_group_ids": "보안그룹", "department": "담당 부서", "owner": "담당자",
    "service_name": "업무 서비스", "criticality": "중요도", "software": "소프트웨어",
    "software_version": "소프트웨어 버전", "lifecycle_status": "관리 상태",
    "aws_last_seen": "AWS 마지막 확인", "aws_missing_since": "AWS에서 안 보임(최근 수집)",
}

# 엑셀 머리글이 한글이어도 알아볼 수 있도록 하는 별칭
HEADER_ALIASES = {
    "자산id": "asset_id", "자산 id": "asset_id", "자산번호": "asset_id", "자산 번호": "asset_id",
    "aws 계정": "aws_account_id", "계정": "aws_account_id", "계정id": "aws_account_id",
    "리전": "region", "리소스 유형": "resource_type", "유형": "resource_type",
    "instance id": "instance_id", "인스턴스id": "instance_id", "인스턴스 id": "instance_id",
    "서버명": "name", "서버 이름": "name", "호스트명": "name", "자산명": "name",
    "ip": "private_ip", "ip주소": "private_ip", "ip 주소": "private_ip", "사설ip": "private_ip",
    "담당부서": "department", "담당 부서": "department", "부서": "department",
    "담당자": "owner", "업무서비스": "service_name", "업무 서비스": "service_name", "서비스": "service_name",
    "중요도": "criticality", "소프트웨어": "software", "버전": "software_version",
    "소프트웨어 버전": "software_version", "상태": "lifecycle_status", "관리 상태": "lifecycle_status",
}

STATUS_NEW, STATUS_CHANGE, STATUS_SAME, STATUS_CHECK = "신규", "변경", "동일", "확인 필요"
STATUSES = (STATUS_NEW, STATUS_CHANGE, STATUS_SAME, STATUS_CHECK)

# 화면에서 고를 수 있는 값
CRITICALITY_OPTIONS = ["", "Low", "Medium", "High", "Critical"]
LIFECYCLE_OPTIONS = ["Active", "Under Review", "Retired"]

# 변경 이력 화면에 보여줄 작업 이름
ACTION_LABELS = {"NEW": "신규 등록", "UPDATE": "변경", "LINK": "기존 자산에 연결", "MANUAL": "화면 수정",
                 "AWS_NOT_SEEN": "AWS에서 안 보임", "AWS_SEEN_AGAIN": "AWS에서 다시 확인됨"}
