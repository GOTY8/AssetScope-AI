"""AWS 네트워크 정보(보안그룹·규칙, 네트워크 카드, 고정 IP) CSV 읽기·검사·저장. 로드맵 2단계 D2.

- 네트워크 정보는 자산처럼 한 줄씩 승인하지 않고, "가장 최근 수집 결과"만 보관합니다.
- 새로 가져오면 그 계정+리전 범위의 내용을 통째로 갈아 끼웁니다. 다른 계정·리전의 내용은 그대로 둡니다.
- 몇 건이 들어왔는지는 가져오기 기록(import_batches.network_counts)에 남깁니다.
- 실제 저장은 register.apply_batch 안에서, 서버 반영과 같은 묶음(트랜잭션)으로 합니다.
  그래서 어느 한 곳에서 오류가 나면 서버 반영까지 전부 취소됩니다.

보안그룹 규칙 파일은 규칙 하나(허용 대상 하나)당 한 줄입니다.
인바운드 규칙이 하나도 없는 보안그룹도 빠지지 않도록 규칙 칸을 비운 한 줄로 적습니다.
"""
from collections import Counter

from .importer import normalize_sg_ids, v

SCOPE_COLS = ["aws_account_id", "region"]

# 파일 종류별 설정: 필요한 열, 한 줄을 구분하는 열, 화면 표시 이름
KINDS = {
    "security_group_rules": {
        "label": "보안그룹 규칙",
        "required": SCOPE_COLS + ["group_id", "group_name", "vpc_id", "group_description",
                                  "protocol", "from_port", "to_port", "source", "source_type", "rule_description"],
        "key": None,  # 같은 보안그룹이 여러 줄에 나옴
    },
    "network_interfaces": {
        "label": "네트워크 카드(ENI)",
        "required": SCOPE_COLS + ["eni_id", "instance_id", "status", "private_ip", "public_ip",
                                  "subnet_id", "vpc_id", "security_group_ids", "description"],
        "key": "eni_id",
    },
    "elastic_ips": {
        "label": "고정 IP(탄력적 IP)",
        "required": SCOPE_COLS + ["allocation_id", "public_ip", "instance_id", "eni_id", "private_ip"],
        "key": "allocation_id",
    },
}

# 가져오기 기록에 남기는 건수 이름 (표 이름과 같음)
COUNT_LABELS = {"security_groups": "보안그룹", "security_group_rules": "보안그룹 규칙",
                "network_interfaces": "네트워크 카드", "elastic_ips": "고정 IP"}


def detect_kind(df):
    """열 이름을 보고 어떤 네트워크 파일인지 알아냅니다. 네트워크 파일이 아니면 None."""
    cols = set(df.columns)
    for kind, spec in KINDS.items():
        if set(spec["required"]) <= cols:
            return kind
    return None


def sort_aws_files(named):
    """함께 올린 AWS 파일들을 서버 파일과 네트워크 파일로 나눕니다.

    named: [(파일 이름, 표)]
    돌려주는 값: (서버 파일 (이름, 표) 또는 None, [(종류, 이름, 표)], 교체 범위 {(계정, 리전)})
    서버 파일이 두 개이거나, 같은 종류의 네트워크 파일이 두 개이거나, 알 수 없는 파일이 있으면 ValueError.
    """
    from .fields import AWS_REQUIRED
    server, files, seen = None, [], {}
    for name, df in named:
        kind = detect_kind(df)
        if kind is None:
            if not set(AWS_REQUIRED) <= set(df.columns):
                raise ValueError(f"{name}: 서버 파일도 네트워크 파일도 아닙니다. (열 이름을 확인해 주세요)")
            if server is not None:
                raise ValueError(f"서버 파일이 두 개입니다: {server[0]}, {name}")
            server = (name, df)
            continue
        if kind in seen:
            raise ValueError(f"{KINDS[kind]['label']} 파일이 두 개입니다: {seen[kind]}, {name}")
        seen[kind] = name
        files.append((kind, name, df))
    scopes = set().union(*(scopes_of(df) for _, df in named)) if named else set()
    return server, files, scopes


def scopes_of(df):
    """파일에 나온 (계정, 리전) 범위 목록."""
    if df is None or df.empty or not set(SCOPE_COLS) <= set(df.columns):
        return set()
    return {(v(r, "aws_account_id"), v(r, "region")) for r in df.to_dict("records")}


def validate(kind, df):
    """반영 전에 파일을 검사합니다. 문제가 있으면 ValueError (어느 줄이 왜 문제인지 적음)."""
    spec = KINDS[kind]
    missing = [c for c in spec["required"] if c not in df.columns]
    if missing:
        raise ValueError(f"{spec['label']} 파일에 필요한 열이 없습니다: " + ", ".join(missing))
    rows = df.to_dict("records")
    must = SCOPE_COLS + [spec["key"] or "group_id"]
    for i, r in enumerate(rows):
        empty = [c for c in must if not v(r, c)]
        if empty:
            raise ValueError(f"{spec['label']} 파일 {i + 2}번 줄: 비어 있으면 안 되는 칸이 있습니다 ({', '.join(empty)})")
    if spec["key"]:
        keys = Counter((v(r, "aws_account_id"), v(r, "region"), v(r, spec["key"])) for r in rows)
        dup = sorted(k[2] for k, n in keys.items() if n > 1)
        if dup:
            raise ValueError(f"{spec['label']} 파일에 같은 ID가 여러 번 있습니다: " + ", ".join(dup))


def _is_empty_rule(r):
    """인바운드 규칙이 없는 보안그룹을 나타내는 줄 (규칙 칸이 모두 비어 있음)."""
    return not any(v(r, c) for c in ("protocol", "from_port", "to_port", "source"))


def summarize(kind, df):
    """화면에 보여 줄 요약: {건수 이름: 개수}. (반영 전 미리보기용, DB를 바꾸지 않음)"""
    rows = df.to_dict("records")
    if kind == "security_group_rules":
        groups = {(v(r, "aws_account_id"), v(r, "region"), v(r, "group_id")) for r in rows}
        return {"security_groups": len(groups), "security_group_rules": sum(not _is_empty_rule(r) for r in rows)}
    return {kind: len(rows)}


def replace_scope(conn, kind, df, scopes, batch_id, ts):
    """scopes(계정, 리전) 범위의 기존 내용을 지우고 이 파일의 내용으로 채웁니다. 넣은 건수를 돌려줍니다.

    트랜잭션은 부르는 쪽(register.apply_batch)이 엽니다. 여기서는 열거나 닫지 않습니다.
    파일에 행이 하나도 없어도 scopes 범위는 비웁니다. (예: 서버를 모두 지워 네트워크 카드가 0개가 됨)
    """
    validate(kind, df)
    rows = df.to_dict("records")
    outside = scopes_of(df) - set(scopes)
    if outside:
        raise ValueError(f"{KINDS[kind]['label']} 파일에 이번 수집 범위 밖의 계정·리전이 있습니다: {sorted(outside)}")
    tables = ["security_groups", "security_group_rules"] if kind == "security_group_rules" else [kind]
    for table in tables:
        for acct, region in scopes:
            conn.execute(f"DELETE FROM {table} WHERE aws_account_id=? AND region=?", (acct, region))

    if kind == "security_group_rules":
        return _insert_security_groups(conn, rows, batch_id, ts)
    if kind == "network_interfaces":
        for r in rows:
            conn.execute("INSERT INTO network_interfaces(aws_account_id,region,eni_id,instance_id,status,private_ip,"
                         "public_ip,subnet_id,vpc_id,security_group_ids,description,batch_id,collected_at)"
                         " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                         (v(r, "aws_account_id"), v(r, "region"), v(r, "eni_id"), v(r, "instance_id"),
                          v(r, "status"), v(r, "private_ip"), v(r, "public_ip"), v(r, "subnet_id"),
                          v(r, "vpc_id"), normalize_sg_ids(v(r, "security_group_ids")), v(r, "description"),
                          batch_id, ts))
        return {"network_interfaces": len(rows)}
    for r in rows:  # elastic_ips
        conn.execute("INSERT INTO elastic_ips(aws_account_id,region,allocation_id,public_ip,instance_id,eni_id,"
                     "private_ip,batch_id,collected_at) VALUES (?,?,?,?,?,?,?,?,?)",
                     (v(r, "aws_account_id"), v(r, "region"), v(r, "allocation_id"), v(r, "public_ip"),
                      v(r, "instance_id"), v(r, "eni_id"), v(r, "private_ip"), batch_id, ts))
    return {"elastic_ips": len(rows)}


def _insert_security_groups(conn, rows, batch_id, ts):
    groups = {}
    n_rules = 0
    for r in rows:
        key = (v(r, "aws_account_id"), v(r, "region"), v(r, "group_id"))
        groups.setdefault(key, (v(r, "group_name"), v(r, "vpc_id"), v(r, "group_description")))
        if _is_empty_rule(r):
            continue
        conn.execute("INSERT INTO security_group_rules(aws_account_id,region,group_id,protocol,from_port,to_port,"
                     "source,source_type,description,batch_id,collected_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                     key + (v(r, "protocol"), v(r, "from_port"), v(r, "to_port"), v(r, "source"),
                            v(r, "source_type"), v(r, "rule_description"), batch_id, ts))
        n_rules += 1
    for key, (name, vpc, desc) in groups.items():
        conn.execute("INSERT INTO security_groups(aws_account_id,region,group_id,group_name,vpc_id,description,"
                     "batch_id,collected_at) VALUES (?,?,?,?,?,?,?,?)", key + (name, vpc, desc, batch_id, ts))
    return {"security_groups": len(groups), "security_group_rules": n_rules}


def load_security_group_rules(conn):
    """화면용: 보안그룹 규칙을 보안그룹 이름과 함께 읽습니다. 규칙이 없는 보안그룹도 한 줄로 나옵니다."""
    import pandas as pd
    return pd.read_sql_query("""
        SELECT g.aws_account_id, g.region, g.group_id, g.group_name, g.vpc_id,
               r.protocol, r.from_port, r.to_port, r.source, r.source_type, r.description AS rule_description,
               g.collected_at
        FROM security_groups g
        LEFT JOIN security_group_rules r
          ON r.aws_account_id=g.aws_account_id AND r.region=g.region AND r.group_id=g.group_id
        ORDER BY g.aws_account_id, g.region, g.group_name, g.group_id, r.id""", conn).fillna("")
