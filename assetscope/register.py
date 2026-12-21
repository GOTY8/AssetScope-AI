"""자산대장(DB) 반영·수정·조회.

- 사용자가 고른 제안만 한 번에 반영하고, 반영 직전 DB를 백업하며, 모든 변경을 audit 표에 남깁니다.
- AWS나 원본 파일은 절대 변경하지 않습니다.
"""
import json
import sqlite3

from . import db, network as net
from .fields import ASSET_FIELDS, AWS_EXTRA, IDENTITY, LABELS, MGMT, STATUS_CHANGE, STATUS_NEW, STATUS_SAME, TECH
from .importer import excel_fields_for, v


def next_asset_id(used):
    n = 1
    while f"AS-{n:03d}" in used:
        n += 1
    return f"AS-{n:03d}"


# ---------------------------------------------------------------- 반영 계획
def plan_decisions(source, selected_main, check_decisions, same):
    """화면에서 고른 내용을 apply_batch가 받는 목록으로 만듭니다.
    selected_main: 체크한 신규/변경 제안, check_decisions: '확인 필요' 처리 결정,
    same: 동일 제안 (AWS일 때는 'AWS 마지막 확인' 날짜 갱신을 위해 함께 반영)"""
    decisions = [{"proposal": p, "action": "new" if p["status"] == STATUS_NEW else "update"} for p in selected_main]
    decisions += check_decisions
    if source == "AWS":
        decisions += [{"proposal": p, "action": "update"} for p in same]
    return decisions


def count_decisions(decisions):
    """(신규, 변경, 기존 자산에 연결) 건수"""
    n_new = sum(d["action"] == "new" for d in decisions)
    n_upd = sum(d["action"] == "update" and d["proposal"]["status"] == STATUS_CHANGE for d in decisions)
    n_link = sum(d["action"] == "link" for d in decisions)
    return n_new, n_upd, n_link


# ---------------------------------------------------------------- 반영
def apply_batch(conn, source, filename, rows_in_file, decisions, not_seen=None, backup_dir=None, network=None):
    """사용자가 고른 항목만 한 번에 반영합니다. 중간에 오류가 나면 전부 취소됩니다.

    decisions: [{"proposal": 제안, "action": "update"|"new"|"link", "target": 연결할 자산 ID}]
    source: "EXCEL" 또는 "AWS"
    not_seen: (AWS만) 이번 수집에서 안 보인 자산 목록 → '안 보임' 표시만 함
    backup_dir: 백업 폴더 (기본: 연결된 DB 파일 옆의 backup 폴더)
    network: (AWS만) 함께 올린 네트워크 파일. {"files": [(종류, 표)], "scopes": {(계정, 리전), ...}}
             scopes 범위의 네트워크 표를 이 파일들의 내용으로 통째로 교체합니다. (network.replace_scope)
    """
    backup_file = db.backup_db(db.db_file_of(conn), backup_dir)  # 실제로 연결된 DB를 백업
    ts = db.now_iso()
    applied = 0
    with db.transaction(conn):
        cur = conn.execute("INSERT INTO import_batches(source,filename,rows_in_file,applied_rows,backup_file,applied_at)"
                           " VALUES (?,?,?,?,?,?)", (source, filename, rows_in_file, 0, backup_file, ts))
        batch_id = cur.lastrowid
        used = {r[0] for r in conn.execute("SELECT asset_id FROM assets")}
        for d in decisions:
            if d["action"] == "new":
                _apply_new(conn, batch_id, d["proposal"], source, filename, ts, used)
            elif d["action"] in ("update", "link"):
                if not _apply_update(conn, batch_id, d, source, filename, ts):
                    continue
            else:
                continue
            applied += 1
        if source == "AWS":
            _mark_not_seen(conn, batch_id, decisions, not_seen or [], filename, ts)
        counts = {}
        for kind, df in (network or {}).get("files", []):
            for name, n in net.replace_scope(conn, kind, df, network["scopes"], batch_id, ts).items():
                counts[name] = counts.get(name, 0) + n
        conn.execute("UPDATE import_batches SET applied_rows=?, network_counts=? WHERE id=?",
                     (applied, json.dumps(counts, ensure_ascii=False) if counts else "", batch_id))
    return {"batch_id": batch_id, "applied": applied, "backup_file": backup_file, "network_counts": counts}


def _apply_new(conn, batch_id, p, source, filename, ts, used):
    values = dict(p["new_values"])
    aid = values.get("asset_id") or next_asset_id(used)
    if aid in used:
        raise ValueError(f"{p['row_no']}번 줄: 자산 ID {aid}는 이미 사용 중입니다.")
    values["asset_id"] = aid
    _insert_asset(conn, values, source, ts)
    used.add(aid)
    db.write_audit(conn, batch_id, aid, "NEW", source, f"{filename} {p['row_no']}번 줄", None, db.asset_dict(conn, aid))


def _apply_update(conn, batch_id, d, source, filename, ts):
    """기존 자산 변경 또는 연결. 실제로 바꾼 것이 있으면 True."""
    p, action = d["proposal"], d["action"]
    aid = p["asset_id"] if action == "update" else d.get("target", "")
    before = db.asset_dict(conn, aid)
    if before is None:
        raise ValueError(f"{p['row_no']}번 줄: 자산 {aid}를 DB에서 찾을 수 없습니다.")
    if action == "link":
        changes = _link_changes(before, p, source)
    else:
        changes = {f: new for f, (_, new) in p["changes"].items()}
    if source == "AWS":
        changes["aws_last_seen"] = ts
        changes["aws_missing_since"] = ""
    if not changes:
        return False
    changes["updated_at"] = ts
    conn.execute("UPDATE assets SET " + ",".join(f"{k}=?" for k in changes) + " WHERE asset_id=?",
                 tuple(changes.values()) + (aid,))
    after = db.asset_dict(conn, aid)
    visible_change = any(before.get(f) != after.get(f) for f in ASSET_FIELDS)
    if visible_change or action == "link":
        db.write_audit(conn, batch_id, aid, "UPDATE" if action == "update" else "LINK", source,
                       f"{filename} {p['row_no']}번 줄", before, after)
    if source == "AWS" and v(before, "aws_missing_since"):
        # '안 보임'이었던 자산이 다시 수집됨 → 언제부터 안 보였는지와 함께 이력에 남김
        db.write_audit(conn, batch_id, aid, "AWS_SEEN_AGAIN", source,
                       f"{filename} {p['row_no']}번 줄: AWS에서 다시 확인됨 "
                       f"(안 보임 표시 시작: {before['aws_missing_since']})", None, None)
    return True


def _mark_not_seen(conn, batch_id, decisions, not_seen, filename, ts):
    """이번 AWS 수집에서 안 보인 자산은 삭제하지 않고 '안 보임' 날짜만 남깁니다."""
    touched = {d.get("target") if d["action"] == "link" else d["proposal"]["asset_id"] for d in decisions}
    for a in not_seen:
        if a["asset_id"] in touched:  # 이번에 다른 Instance ID로 연결(서버 교체)된 자산
            continue
        if not v(a, "aws_missing_since"):
            conn.execute("UPDATE assets SET aws_missing_since=? WHERE asset_id=?", (ts, a["asset_id"]))
            db.write_audit(conn, batch_id, a["asset_id"], "AWS_NOT_SEEN", "AWS",
                           f"{filename}: 이번 AWS 수집에서 보이지 않음 (삭제하지 않음)", None, None)


def _insert_asset(conn, values, source, ts):
    row = {f: values.get(f, "") or "" for f in ASSET_FIELDS}
    if not row["lifecycle_status"]:
        row["lifecycle_status"] = "Active"
    row["aws_last_seen"] = ts if source == "AWS" else ""
    row["aws_missing_since"] = ""
    row["created_at"] = row["updated_at"] = ts
    cols = list(row)
    try:
        conn.execute(f"INSERT INTO assets ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                     tuple(row.values()))
    except sqlite3.IntegrityError:
        raise ValueError(f"자산 {row['asset_id']}: 같은 AWS Instance ID가 이미 다른 자산에 등록되어 있습니다.")


def _link_changes(before, p, source):
    """'확인 필요' 항목을 사용자가 고른 기존 자산에 연결할 때 바꿀 값."""
    nv = p.get("new_values") or {}
    out = {}
    if source == "AWS":
        for f in IDENTITY:
            if v(before, f) and v(before, f) != nv.get(f, ""):
                if f == "instance_id":
                    # 서버 교체: 기존 자산의 Instance ID를 새 서버로 바꿈 (이력에 남음)
                    out[f] = nv.get(f, "")
                    continue
                raise ValueError(f"{p['row_no']}번 줄: {LABELS[f]}가 달라 연결할 수 없습니다.")
            if nv.get(f):
                out[f] = nv[f]
        for f in TECH:
            if nv.get(f) and nv[f] != v(before, f):
                out[f] = nv[f]
        for f in AWS_EXTRA:  # 파일에 있던 열만 들어 있음. 빈 칸도 반영
            if f in nv and nv[f] != v(before, f):
                out[f] = nv[f]
    else:
        fields, _ = excel_fields_for(before)
        for f in fields:
            if nv.get(f) and nv[f] != v(before, f):
                out[f] = nv[f]
        for f, (_, new) in p.get("changes", {}).items():
            if f in fields:
                out[f] = new
    return out


# ---------------------------------------------------------------- 화면에서 직접 수정
def update_management(conn, asset_id, updates, reason):
    """자산대장 화면에서 관리 정보를 직접 고칠 때 사용합니다. 바뀐 항목 이름 목록을 돌려줍니다."""
    if not reason.strip():
        raise ValueError("변경 사유를 입력해 주세요.")
    bad = [k for k in updates if k not in MGMT]
    if bad:
        raise ValueError("관리 정보만 수정할 수 있습니다: " + ", ".join(bad))
    before = db.asset_dict(conn, asset_id)
    if before is None:
        raise ValueError("자산을 찾을 수 없습니다.")
    changed = {k: val for k, val in updates.items() if str(before.get(k) or "") != val}
    if not changed:
        return []
    ts = db.now_iso()
    with db.transaction(conn):
        conn.execute("UPDATE assets SET " + ",".join(f"{k}=?" for k in changed) + ",updated_at=? WHERE asset_id=?",
                     tuple(changed.values()) + (ts, asset_id))
        db.write_audit(conn, None, asset_id, "MANUAL", "화면 수정", reason.strip(), before, db.asset_dict(conn, asset_id))
    return list(changed)


# ---------------------------------------------------------------- 조회
SPECIAL_VIEWS = ["전체", "AWS에서 안 보임", "AWS 미확인(엑셀로만 등록)", "담당 부서 미입력"]
SEARCH_COLUMNS = ["asset_id", "name", "private_ip", "instance_id", "department", "owner", "service_name", "software"]


def filter_assets(assets, text="", dept="전체", crit="전체", special="전체"):
    """자산대장 화면의 검색·필터."""
    shown = assets
    if text.strip():
        shown = shown[shown[SEARCH_COLUMNS].apply(
            lambda s: s.str.contains(text.strip(), case=False, regex=False)).any(axis=1)]
    if dept != "전체":
        shown = shown[shown["department"] == dept]
    if crit != "전체":
        shown = shown[shown["criticality"] == crit]
    if special == "AWS에서 안 보임":
        shown = shown[shown["aws_missing_since"] != ""]
    elif special == "AWS 미확인(엑셀로만 등록)":
        shown = shown[shown["aws_last_seen"] == ""]
    elif special == "담당 부서 미입력":
        shown = shown[shown["department"] == ""]
    return shown
