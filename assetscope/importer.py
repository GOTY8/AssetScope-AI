"""엑셀 자산대장 / AWS CSV 파일을 읽고, DB와 비교해 '변경 제안'을 만듭니다.

여기서는 DB를 바꾸지 않습니다. 실제 반영은 register.apply_batch가 합니다.
"""
import io
import re
from collections import Counter

import pandas as pd

from .fields import (ASSET_FIELDS, AWS_EXTRA, AWS_REQUIRED, HEADER_ALIASES, IDENTITY, LABELS, MGMT, SCOPE,
                     STATUS_CHANGE, STATUS_CHECK, STATUS_NEW, STATUS_SAME, STATUSES, TECH)


# ---------------------------------------------------------------- 파일 읽기
def read_upload(data: bytes, filename: str) -> pd.DataFrame:
    if filename.lower().endswith((".xlsx", ".xlsm")):
        df = pd.read_excel(io.BytesIO(data), sheet_name=0, dtype=str, keep_default_na=False)
    else:
        try:
            df = pd.read_csv(io.BytesIO(data), dtype=str, keep_default_na=False, encoding="utf-8-sig")
        except UnicodeDecodeError:  # 한국어 윈도우 엑셀에서 저장한 CSV
            df = pd.read_csv(io.BytesIO(data), dtype=str, keep_default_na=False, encoding="cp949")
    renamed = {}
    for c in df.columns:
        key = str(c).strip()
        renamed[c] = HEADER_ALIASES.get(key.lower(), key)
    df = df.rename(columns=renamed)
    df = df.loc[:, ~df.columns.duplicated()]
    df = df.fillna("").astype(str).apply(lambda col: col.str.strip())
    # 완전히 빈 줄은 무시
    df = df[(df != "").any(axis=1)].reset_index(drop=True)
    return df


def template_excel() -> bytes:
    """빈 자산대장 엑셀 양식."""
    buf = io.BytesIO()
    pd.DataFrame(columns=list(ASSET_FIELDS)).to_excel(buf, index=False)
    return buf.getvalue()


# ---------------------------------------------------------------- 작은 도우미
def v(row, key):
    return str(row.get(key, "") or "").strip()


def key_of(row):
    return tuple(v(row, k) for k in IDENTITY)


def _duplicates(values):
    """두 번 이상 나온 값들의 집합."""
    return {x for x, n in Counter(values).items() if n > 1}


def _same_name_or_ip(row, recs):
    """서버 이름 또는 IP가 같은 기존 자산들."""
    return [a for a in recs
            if (v(row, "name") and v(a, "name") == v(row, "name"))
            or (v(row, "private_ip") and v(a, "private_ip") == v(row, "private_ip"))]


def normalize_sg_ids(text):
    """보안그룹 ID 목록을 같은 모양으로: 구분자(; , 공백) 상관없이 중복 없이 정렬해 ";"로 잇습니다."""
    return ";".join(sorted({x for x in re.split(r"[;,\s]+", str(text or "")) if x}))


def aws_extra_columns(df):
    """AWS 파일에 실제로 있는 서버 추가 정보 열. (예전 형식 파일이면 일부 또는 전부 없음)"""
    return [f for f in AWS_EXTRA if f in df.columns]


def _aws_extra_values(row, present):
    """파일에 있는 서버 추가 정보 열의 값. 빈 칸도 "없음"이라는 값으로 그대로 돌려줍니다."""
    out = {f: v(row, f) for f in present}
    if "security_group_ids" in out:
        out["security_group_ids"] = normalize_sg_ids(out["security_group_ids"])
    return out


def _proposal(row_no, status, asset_id, changes, note, candidates=None, new_values=None):
    return {"row_no": row_no, "status": status, "asset_id": asset_id or "",
            "changes": changes, "note": note, "candidates": candidates or [],
            "new_values": new_values or {}}


def _changes(current, row, fields):
    """빈 칸은 무시하고, 값이 다른 항목만 {필드: (현재, 새 값)}로 돌려줍니다."""
    out = {}
    for f in fields:
        new = v(row, f)
        if new and new != str(current.get(f) or ""):
            out[f] = (str(current.get(f) or ""), new)
    return out


def notable_changes(changes):
    """보안 관점에서 사람이 꼭 봐야 할 AWS 변화. 화면에 경고로 보여 줄 이름 목록.
    (인터넷 노출 판단·리포트는 3단계. 여기서는 '눈에 띄게 보여 주기'만 함)"""
    out = []
    if "public_ip" in changes and changes["public_ip"][1]:
        out.append("공인 IP 생김" if not changes["public_ip"][0] else "공인 IP 바뀜")
    if "security_group_ids" in changes:
        out.append("보안그룹 바뀜")
    return out


def is_routine_aws_change(p):
    """AWS가 보고하는 관측 정보(상태·VPC·서브넷·공인 IP 없어짐 등)만 바뀐 '변경'인지.
    이런 항목은 한 줄씩 고르지 않고 자동으로 갱신하며, 변경 이력에는 그대로 남깁니다."""
    ch = p["changes"]
    return (p["status"] == STATUS_CHANGE and bool(ch) and all(f in AWS_EXTRA for f in ch)
            and not notable_changes(ch))


def group_by_status(proposals):
    """{상태: [제안, ...]} (신규·변경·동일·확인 필요 순서)"""
    return {s: [p for p in proposals if p["status"] == s] for s in STATUSES}


# ---------------------------------------------------------------- AWS CSV 비교
def classify_aws(df, assets: pd.DataFrame):
    """AWS CSV 각 줄을 신규/변경/동일/확인 필요로 나눕니다.
    돌려주는 값: (제안 목록, 이번 수집 범위에서 보이지 않은 기존 자산 목록)"""
    missing_cols = [c for c in AWS_REQUIRED if c not in df.columns]
    if missing_cols:
        raise ValueError("AWS CSV에 필요한 열이 없습니다: " + ", ".join(missing_cols))
    recs = assets.to_dict("records")
    rows = df.to_dict("records")
    by_key = {key_of(a): a for a in recs if v(a, "instance_id")}
    present = aws_extra_columns(df)
    dup = _duplicates(key_of(r) for r in rows)
    proposals = []
    seen = set()
    for i, row in enumerate(rows):
        n = i + 2  # 엑셀/CSV 기준 줄 번호(머리글이 1번 줄)
        k = key_of(row)
        if not v(row, "instance_id"):
            proposals.append(_proposal(n, STATUS_CHECK, "", {}, "Instance ID가 비어 있습니다."))
            continue
        if k in dup:
            proposals.append(_proposal(n, STATUS_CHECK, "", {}, "파일 안에 같은 Instance ID가 여러 번 있습니다."))
            continue
        seen.add(k)
        if k in by_key:
            proposals.append(_aws_known_proposal(n, by_key[k], row, present))
        else:
            proposals.append(_aws_unknown_proposal(n, row, recs, present))
    # 이번 수집 범위(계정+리전) 안에서 보이지 않은 자산
    scopes = {(v(r, "aws_account_id"), v(r, "region")) for r in rows}
    not_seen = [a for a in recs if v(a, "instance_id")
                and (v(a, "aws_account_id"), v(a, "region")) in scopes and key_of(a) not in seen]
    return proposals, not_seen


def _aws_known_proposal(n, cur, row, present=()):
    """이미 DB에 같은 Instance ID가 있는 줄."""
    ch = _changes(cur, row, TECH)
    for f, new in _aws_extra_values(row, present).items():  # 빈 칸도 반영 (예: 공인 IP가 사라짐)
        if new != v(cur, f):
            ch[f] = (v(cur, f), new)
    st = STATUS_CHANGE if ch else STATUS_SAME
    note = "AWS 정보 변경" if ch else ("AWS에서 다시 확인됨" if v(cur, "aws_missing_since") else "")
    if notable_changes(ch):
        note = "⚠ " + ", ".join(notable_changes(ch)) + " / " + note
    return _proposal(n, st, cur["asset_id"], ch, note)


def _aws_unknown_proposal(n, row, recs, present=()):
    """고유 ID로는 못 찾은 줄 → 이름/IP가 같은 자산이 있으면 '확인 필요', 없으면 '신규'."""
    cands = [a for a in _same_name_or_ip(row, recs)
             if all(v(a, s) in ("", v(row, s)) for s in SCOPE)]
    new_values = {f: v(row, f) for f in IDENTITY + TECH}
    new_values.update(_aws_extra_values(row, present))  # 파일에 있던 열만 (연결할 때 빈 칸도 반영하기 위해)
    if cands:
        hints = []
        for a in cands:
            hint = a["asset_id"]
            hint += " (Instance ID 없음, 엑셀로만 등록됨)" if not v(a, "instance_id") else f" (다른 Instance ID {v(a, 'instance_id')}: 서버 교체?)"
            hints.append(hint)
        return _proposal(n, STATUS_CHECK, "", {}, "이름 또는 IP가 같은 자산: " + "; ".join(hints),
                         [a["asset_id"] for a in cands], new_values)
    return _proposal(n, STATUS_NEW, "", {f: ("", val) for f, val in new_values.items() if val},
                     "DB에 없는 AWS 자산", new_values=new_values)


# ---------------------------------------------------------------- 엑셀 자산대장 비교
def classify_excel(df, assets: pd.DataFrame):
    """엑셀 각 줄을 신규/변경/동일/확인 필요로 나눕니다."""
    if "asset_id" not in df.columns and "instance_id" not in df.columns and "name" not in df.columns:
        raise ValueError("엑셀에 asset_id(자산 ID), instance_id, name(서버 이름) 중 하나 이상의 열이 필요합니다.")
    recs = assets.to_dict("records")
    by_id = {a["asset_id"]: a for a in recs}
    by_key = {key_of(a): a for a in recs if v(a, "instance_id")}
    rows = df.to_dict("records")
    dup_ids = _duplicates(v(r, "asset_id") for r in rows if v(r, "asset_id"))
    dup_keys = _duplicates(key_of(r) for r in rows if v(r, "instance_id"))
    proposals = []
    for i, row in enumerate(rows):
        n = i + 2
        aid = v(row, "asset_id")
        if aid in dup_ids or (v(row, "instance_id") and key_of(row) in dup_keys):
            proposals.append(_proposal(n, STATUS_CHECK, aid, {}, "파일 안에 같은 자산 ID 또는 Instance ID가 여러 번 있습니다."))
            continue
        cur = by_id.get(aid) if aid else None
        key_hit = by_key.get(key_of(row)) if v(row, "instance_id") else None
        if cur is None and key_hit is not None:
            if aid:  # 자산 ID는 처음 보는데 Instance ID는 다른 자산에 등록되어 있음
                proposals.append(_proposal(n, STATUS_CHECK, "", {},
                                           f"Instance ID가 이미 {key_hit['asset_id']}에 등록되어 있습니다.",
                                           [key_hit["asset_id"]]))
                continue
            cur = key_hit
        if cur is not None:
            if key_hit is not None and key_hit["asset_id"] != cur["asset_id"]:
                proposals.append(_proposal(n, STATUS_CHECK, cur["asset_id"], {},
                                           f"Instance ID가 다른 자산({key_hit['asset_id']})에 등록되어 있습니다.",
                                           [cur["asset_id"], key_hit["asset_id"]]))
                continue
            proposals.append(_excel_update_proposal(n, cur, row))
            continue
        proposals.append(_excel_new_proposal(n, aid, row, recs))
    return proposals


def _excel_new_proposal(n, aid, row, recs):
    """DB에 없는 자산 줄."""
    if not v(row, "name") and not v(row, "instance_id"):
        return _proposal(n, STATUS_CHECK, aid, {}, "서버 이름과 Instance ID가 모두 비어 있습니다.")
    cands = _same_name_or_ip(row, recs)
    new_values = {f: v(row, f) for f in ASSET_FIELDS if f != "asset_id" and f not in AWS_EXTRA}  # AWS 전용 항목 제외
    new_values["asset_id"] = aid
    if cands:
        return _proposal(n, STATUS_CHECK, aid, {},
                         "이름 또는 IP가 같은 자산이 이미 있습니다: " + ", ".join(a["asset_id"] for a in cands),
                         [a["asset_id"] for a in cands], new_values)
    return _proposal(n, STATUS_NEW, aid, {f: ("", val) for f, val in new_values.items() if val and f != "asset_id"},
                     "DB에 없는 자산", new_values=new_values)


def excel_fields_for(cur):
    """엑셀이 고칠 수 있는 항목. AWS에서 확인된 자산이면 이름/IP/식별정보는 AWS 우선.
    돌려주는 값: (고칠 수 있는 항목, 이미 값이 있어 고칠 수 없는 식별 항목)"""
    if v(cur, "aws_last_seen"):
        return MGMT, []
    blank_identity = [f for f in IDENTITY if not v(cur, f)]
    return MGMT + TECH + blank_identity, [f for f in IDENTITY if v(cur, f)]


def _excel_update_proposal(n, cur, row):
    fields, locked_identity = excel_fields_for(cur)
    ch = _changes(cur, row, fields)
    notes = []
    if v(cur, "aws_last_seen"):
        diff = [LABELS[f] for f in TECH + IDENTITY if v(row, f) and v(row, f) != v(cur, f)]
        if diff:
            notes.append("참고: AWS 값과 다름(" + ", ".join(diff) + ") → AWS 값 유지")
    extra = [LABELS[f] for f in AWS_EXTRA if v(row, f) and v(row, f) != v(cur, f)]
    if extra:
        notes.append("참고: " + ", ".join(extra) + "은(는) AWS에서만 바꿀 수 있어 반영하지 않음")
    conflict = [f for f in locked_identity if v(row, f) and v(row, f) != v(cur, f)]
    if conflict:
        return _proposal(n, STATUS_CHECK, cur["asset_id"], ch,
                         "등록된 값과 다른 식별 정보: " + ", ".join(LABELS[f] for f in conflict) + " (반영하지 않음)",
                         [cur["asset_id"]])
    return _proposal(n, STATUS_CHANGE if ch else STATUS_SAME, cur["asset_id"], ch, " / ".join(notes))
