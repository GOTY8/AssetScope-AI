"""AssetScope AI - 로컬 DB(data/assetscope.db)를 기준으로 하는 자산대장 화면.

실행: .\\.venv\\Scripts\\python.exe -m streamlit run app.py
AWS나 원본 파일은 변경하지 않습니다. AI 미연동.
"""
import hashlib
import json

import pandas as pd
import streamlit as st

from assetscope import db, importer, network, register
from assetscope.fields import (ACTION_LABELS, ASSET_FIELDS, CRITICALITY_OPTIONS, LABELS, LIFECYCLE_OPTIONS,
                               STATUS_CHANGE, STATUS_CHECK, STATUS_NEW, STATUS_SAME, STATUSES)

st.set_page_config(page_title="AssetScope AI", page_icon="🔎", layout="wide")

ICON = {STATUS_NEW: "🟢 신규", STATUS_CHANGE: "🟡 변경", STATUS_SAME: "⚪ 동일", STATUS_CHECK: "🔴 확인 필요"}
ACTION_SKIP, ACTION_NEW, ACTION_LINK = "건너뛰기", "신규 등록", "기존 자산에 연결"

if "upload_round" not in st.session_state:
    st.session_state.upload_round = 0


def korean(df, cols):
    return df[cols].rename(columns={c: LABELS.get(c, c) for c in cols})


def change_text(changes):
    return ", ".join(f"{LABELS.get(f, f)}: {old or '(빈칸)'} → {new}" for f, (old, new) in changes.items())


# ------------------------------------------------------------------ 사이드바
st.sidebar.title("AssetScope AI")
page = st.sidebar.radio("메뉴", ["📋 자산대장", "📥 데이터 가져오기", "🛡 보안그룹 규칙", "🕘 변경 이력"])
st.sidebar.caption(f"기준 DB: {db.default_db_path().name}")
st.sidebar.caption("로컬 실증용 · AWS 변경 없음 · AI 미연동")


# ------------------------------------------------------------------ 1. 자산대장
def page_assets():
    st.title("📋 자산대장")
    st.caption("이 목록(로컬 DB)이 자산 현황의 기준입니다. 파일로 추가·갱신하려면 왼쪽 '데이터 가져오기' 메뉴를 쓰세요.")
    with db.open_db() as conn:
        assets = db.load_assets(conn)
    if assets.empty:
        st.info("아직 등록된 자산이 없습니다. 왼쪽 메뉴 **📥 데이터 가져오기**에서 엑셀 자산대장이나 AWS CSV를 올려 처음 등록을 시작하세요.")
        return

    c = st.columns(4)
    c[0].metric("전체 자산", len(assets))
    c[1].metric("AWS에서 확인됨", int((assets["aws_last_seen"] != "").sum()))
    c[2].metric("최근 AWS 수집에서 안 보임", int((assets["aws_missing_since"] != "").sum()))
    c[3].metric("담당 부서 미입력", int((assets["department"] == "").sum()))

    f = st.columns([3, 2, 2, 2])
    text = f[0].text_input("검색", placeholder="자산 ID, 서버 이름, IP, Instance ID, 담당자, 부서, 서비스, 소프트웨어")
    dept = f[1].selectbox("담당 부서", ["전체"] + sorted(x for x in assets["department"].unique() if x))
    crit = f[2].selectbox("중요도", ["전체"] + sorted(x for x in assets["criticality"].unique() if x))
    special = f[3].selectbox("점검용 보기", register.SPECIAL_VIEWS)
    shown = register.filter_assets(assets, text, dept, crit, special)

    view_cols = ["asset_id", "name", "private_ip", "public_ip", "state", "instance_id", "security_group_ids", "department", "owner", "service_name",
                 "criticality", "software", "software_version", "lifecycle_status", "aws_last_seen", "aws_missing_since"]
    st.write(f"검색 결과 **{len(shown)}개** / 전체 {len(assets)}개")
    st.dataframe(korean(shown, view_cols), width="stretch", hide_index=True)
    st.download_button("현재 목록 CSV로 내려받기", shown.to_csv(index=False).encode("utf-8-sig"),
                       file_name="asset_register.csv", mime="text/csv")
    edit_form(assets, shown)


def edit_form(assets, shown):
    st.subheader("자산 관리 정보 수정")
    st.caption("서버 이름·IP 같은 기술 정보는 파일 가져오기로만 바뀝니다. 여기서는 담당·업무·소프트웨어 정보만 고칩니다.")
    if shown.empty:
        return
    sel = st.selectbox("수정할 자산", shown["asset_id"].tolist(),
                       format_func=lambda i: f"{i} | {shown.loc[shown['asset_id'] == i, 'name'].iloc[0]}")
    rec = assets.loc[assets["asset_id"] == sel].iloc[0].to_dict()
    crit_opts, life_opts = CRITICALITY_OPTIONS, LIFECYCLE_OPTIONS
    with st.form("edit_form"):
        a, b = st.columns(2)
        upd = {
            "department": a.text_input("담당 부서", rec["department"]),
            "owner": b.text_input("담당자", rec["owner"]),
            "service_name": a.text_input("업무 서비스", rec["service_name"]),
            "criticality": b.selectbox("중요도", crit_opts, crit_opts.index(rec["criticality"]) if rec["criticality"] in crit_opts else 0),
            "software": a.text_input("소프트웨어", rec["software"]),
            "software_version": b.text_input("소프트웨어 버전", rec["software_version"]),
            "lifecycle_status": a.selectbox("관리 상태", life_opts, life_opts.index(rec["lifecycle_status"]) if rec["lifecycle_status"] in life_opts else 0),
        }
        reason = st.text_input("변경 사유 (필수)", placeholder="예: 담당자 변경 확인")
        go = st.form_submit_button("저장")
    if go:
        try:
            with db.open_db() as conn:
                changed = register.update_management(conn, sel, {k: str(x).strip() for k, x in upd.items()}, reason)
            if changed:
                st.success("저장했습니다: " + ", ".join(LABELS[k] for k in changed))
                st.rerun()
            else:
                st.info("바뀐 항목이 없습니다.")
        except Exception as e:
            st.error(f"저장하지 못했습니다: {e}")


# ------------------------------------------------------------------ 2. 데이터 가져오기
def page_import():
    st.title("📥 데이터 가져오기")
    st.caption("파일을 올리면 DB와 비교해 결과를 보여줍니다. **반영 버튼을 누르기 전에는 DB가 바뀌지 않습니다.**")
    if "last_result" in st.session_state:
        st.success(st.session_state.pop("last_result"))

    src = st.radio("어떤 파일을 올리나요?", ["엑셀 자산대장 (.xlsx / .csv)", "AWS 수집 CSV"], horizontal=True)
    source = "EXCEL" if src.startswith("엑셀") else "AWS"
    if source == "EXCEL":
        st.caption("엑셀은 담당 부서·담당자·업무 서비스·중요도·소프트웨어를 고칩니다. "
                   "서버 이름·IP는 AWS에서 확인되지 않은 자산일 때만 반영됩니다(AWS 값 우선).")
        st.download_button("빈 자산대장 엑셀 양식 내려받기", importer.template_excel(),
                           file_name="asset_register_template.xlsx")
    else:
        st.caption("AWS CSV는 서버 이름·IP·상태 같은 기술 정보를 고칩니다. CSV에 없는 자산은 삭제하지 않고 '안 보임'으로 표시만 합니다. "
                   "수집 스크립트가 만든 폴더(data\\aws_collect_날짜_시각)의 CSV 4개를 **한 번에** 올리세요.")

    up = st.file_uploader("파일 선택", type=["xlsx", "csv"] if source == "EXCEL" else ["csv"],
                          accept_multiple_files=(source == "AWS"),
                          key=f"upload_{source}_{st.session_state.upload_round}")
    uploads = (up or []) if source == "AWS" else ([up] if up else [])
    if not uploads:
        return
    tag = hashlib.md5(b"".join(u.getvalue() for u in uploads)).hexdigest()[:8] + str(st.session_state.upload_round)
    try:
        named = [(u.name, importer.read_upload(u.getvalue(), u.name)) for u in uploads]
        net_files, scopes = [], set()
        if source == "AWS":
            server, net_files, scopes = network.sort_aws_files(named)
            for kind, _, ndf in net_files:
                network.validate(kind, ndf)
        else:
            server = named[0]
        with db.open_db() as conn:
            assets = db.load_assets(conn)
        df = server[1] if server else pd.DataFrame()
        if server is None:
            proposals, not_seen = [], []
        elif source == "AWS":
            proposals, not_seen = importer.classify_aws(df, assets)
        else:
            proposals, not_seen = importer.classify_excel(df, assets), []
    except Exception as e:
        st.error(f"파일을 확인해 주세요: {e}")
        return

    groups = importer.group_by_status(proposals)
    if server is not None:
        c = st.columns(5)
        c[0].metric("서버 파일의 행", len(df))
        for col, s in zip(c[1:], STATUSES):
            col.metric(ICON[s], len(groups[s]))
    elif source == "AWS":
        st.info("서버 파일 없이 네트워크 파일만 올렸습니다. 자산대장은 바뀌지 않고 네트워크 정보만 교체됩니다.")

    routine = [p for p in groups[STATUS_CHANGE] if importer.is_routine_aws_change(p)] if source == "AWS" else []
    selected_main = select_main(groups, assets, tag, routine) if server is not None else []
    show_routine(routine)
    check_decisions = select_check(groups, assets, tag)
    show_same_and_not_seen(groups, not_seen, source)
    net = show_network_summary(net_files, scopes)
    decisions = register.plan_decisions(source, selected_main + routine, check_decisions, groups[STATUS_SAME])
    names = [n for n, _ in named]
    filename = names[0] if len(names) == 1 else f"{server[0] if server else names[0]} 외 {len(names) - 1}개"
    apply_section(source, filename, len(df), decisions, not_seen, groups, tag, net)


def show_routine(routine):
    """관측 정보만 바뀐 서버: 한 줄씩 고르지 않고 자동 갱신 (변경 이력에는 남음)"""
    if not routine:
        return
    with st.expander(f"🔄 관측 정보만 바뀐 서버 {len(routine)}건 — 자동 갱신 (변경 이력에 남음)"):
        st.caption("서버 상태·VPC·서브넷처럼 AWS가 알려 주는 값만 바뀐 항목입니다. 반영할 때 함께 갱신됩니다. "
                   "공인 IP가 생기거나 보안그룹이 바뀐 서버는 여기에 넣지 않고 ① 목록에 ⚠ 표시로 보여 줍니다.")
        st.dataframe(pd.DataFrame([{"줄": p["row_no"], "자산 ID": p["asset_id"], "바뀌는 내용": change_text(p["changes"])}
                                   for p in routine]), hide_index=True, width="stretch")


def show_network_summary(net_files, scopes):
    """네트워크 파일 요약. 반영하면 아래 범위의 기존 네트워크 정보를 이 파일 내용으로 통째로 교체합니다."""
    if not net_files:
        return None
    st.subheader("🛡 네트워크 정보 (보안그룹 규칙 · 네트워크 카드 · 고정 IP)")
    st.caption("네트워크 정보는 한 줄씩 고르지 않고, 반영하면 아래 범위(계정·리전)의 기존 내용을 이 파일 내용으로 통째로 바꿉니다.")
    rows = []
    for kind, name, ndf in net_files:
        counts = network.summarize(kind, ndf)
        rows.append({"파일": name, "종류": network.KINDS[kind]["label"],
                     "건수": ", ".join(f"{network.COUNT_LABELS[k]} {n}" for k, n in counts.items())})
    st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch")
    st.caption("교체 범위: " + ", ".join(f"{a} / {r}" for a, r in sorted(scopes)))
    return {"files": [(kind, ndf) for kind, _, ndf in net_files], "scopes": scopes}


def select_main(groups, assets, tag, routine=()):
    """① 신규 + 변경: 체크박스로 고르기 (기본은 전부 선택). 관측 정보만 바뀐 항목(routine)은 빼고 보여 줌"""
    st.subheader("① 신규 · 변경 항목")
    skip = {id(p) for p in routine}
    main = [p for p in groups[STATUS_NEW] + groups[STATUS_CHANGE] if id(p) not in skip]
    if not main:
        st.caption("신규·변경 항목이 없습니다.")
        return []
    names = dict(zip(assets["asset_id"], assets["name"])) if not assets.empty else {}
    table = pd.DataFrame([{
        "반영": True, "상태": ICON[p["status"]], "줄": p["row_no"],
        "자산 ID": p["asset_id"] or "(자동 발급)" if p["status"] == STATUS_NEW else p["asset_id"],
        "서버 이름": p["new_values"].get("name") or (p["changes"].get("name", ("", ""))[1])
                     or names.get(p["asset_id"], ""),
        "바뀌는 내용": change_text(p["changes"]), "메모": p["note"]} for p in main])
    b1, b2, _ = st.columns([1, 1, 4])
    if b1.button("전체 선택", key=f"all_{tag}"):
        st.session_state[f"default_{tag}"] = True
        st.session_state.pop(f"main_{tag}", None)
    if b2.button("전체 해제", key=f"none_{tag}"):
        st.session_state[f"default_{tag}"] = False
        st.session_state.pop(f"main_{tag}", None)
    table["반영"] = st.session_state.get(f"default_{tag}", True)
    edited = st.data_editor(table, key=f"main_{tag}", hide_index=True, width="stretch",
                            disabled=[c for c in table.columns if c != "반영"],
                            column_config={"반영": st.column_config.CheckboxColumn("반영", width="small")})
    return [p for p, ok in zip(main, edited["반영"].tolist()) if ok]


def select_check(groups, assets, tag):
    """② 확인 필요: 한 줄씩 처리 방법 고르기"""
    st.subheader("② 확인 필요 항목")
    if not groups[STATUS_CHECK]:
        st.caption("확인 필요 항목이 없습니다.")
        return []
    st.caption("자동으로 판단하지 않은 항목입니다. 처리 방법을 고르세요. 기본값은 '건너뛰기'입니다.")
    ids = [""] + assets["asset_id"].tolist()
    ctable = pd.DataFrame([{
        "처리": ACTION_SKIP, "연결할 자산 ID": (p["candidates"][0] if p["candidates"] else ""),
        "줄": p["row_no"], "자산 ID(파일)": p["asset_id"],
        "서버 이름": p["new_values"].get("name", ""), "이유": p["note"]} for p in groups[STATUS_CHECK]])
    cedit = st.data_editor(ctable, key=f"check_{tag}", hide_index=True, width="stretch",
                           disabled=["줄", "자산 ID(파일)", "서버 이름", "이유"],
                           column_config={
                               "처리": st.column_config.SelectboxColumn("처리", options=[ACTION_SKIP, ACTION_NEW, ACTION_LINK], required=True),
                               "연결할 자산 ID": st.column_config.SelectboxColumn("연결할 자산 ID", options=ids)})
    decisions = []
    for p, (_, r) in zip(groups[STATUS_CHECK], cedit.iterrows()):
        if r["처리"] == ACTION_NEW:
            if not p["new_values"]:
                st.warning(f"{p['row_no']}번 줄은 신규 등록할 수 없는 항목입니다. 파일을 고친 뒤 다시 올려 주세요.")
                continue
            decisions.append({"proposal": p, "action": "new"})
        elif r["처리"] == ACTION_LINK:
            if not r["연결할 자산 ID"]:
                st.warning(f"{p['row_no']}번 줄: 연결할 자산 ID를 골라 주세요.")
                continue
            decisions.append({"proposal": p, "action": "link", "target": r["연결할 자산 ID"]})
    return decisions


def show_same_and_not_seen(groups, not_seen, source):
    with st.expander(f"⚪ 동일 항목 {len(groups[STATUS_SAME])}건 (바뀌는 내용 없음)"):
        if groups[STATUS_SAME]:
            st.dataframe(pd.DataFrame([{"줄": p["row_no"], "자산 ID": p["asset_id"], "메모": p["note"]}
                                       for p in groups[STATUS_SAME]]), hide_index=True, width="stretch")
        if source == "AWS":
            st.caption("AWS 동일 항목은 반영할 때 'AWS 마지막 확인' 날짜만 갱신됩니다.")
    if not_seen:
        st.warning(f"이번 AWS 수집에서 보이지 않은 자산 {len(not_seen)}개가 있습니다. "
                   "반영하면 삭제하지 않고 '안 보임'으로 표시만 합니다.")
        st.dataframe(pd.DataFrame([{"자산 ID": a["asset_id"], "서버 이름": a["name"], "Instance ID": a["instance_id"]}
                                   for a in not_seen]), hide_index=True, width="stretch")


def counts_text(counts):
    return ", ".join(f"{network.COUNT_LABELS.get(k, k)} {n}" for k, n in counts.items())


def apply_section(source, filename, rows_in_file, decisions, not_seen, groups, tag, net=None):
    """③ 반영"""
    st.subheader("③ 반영")
    n_new, n_upd, n_link = register.count_decisions(decisions)
    st.write(f"반영 예정: **신규 {n_new}건 · 변경 {n_upd}건 · 기존 자산에 연결 {n_link}건**"
             + (f" · 안 보임 표시 {len(not_seen)}건" if not_seen else "")
             + (f" · 네트워크 파일 {len(net['files'])}개 교체" if net else ""))
    if not (n_new or n_upd or n_link or not_seen or net or (source == "AWS" and groups[STATUS_SAME])):
        st.info("반영할 항목이 없습니다.")
        return
    ok = st.checkbox("위 내용을 확인했고 DB에 반영합니다. (반영 직전 DB는 backup 폴더에 자동 백업됩니다)", key=f"ok_{tag}")
    if st.button("선택한 항목 반영", type="primary", disabled=not ok, key=f"apply_{tag}"):
        try:
            with db.open_db() as conn:
                res = register.apply_batch(conn, source, filename, rows_in_file, decisions, not_seen, network=net)
            st.session_state.last_result = (f"반영 완료: {res['applied']}건을 DB에 반영했습니다. "
                                            + (f"네트워크 정보: {counts_text(res['network_counts'])}. " if net else "")
                                            + f"백업 파일: {res['backup_file'] or '(첫 반영이라 백업할 DB 없음)'}")
            st.session_state.upload_round += 1
            st.rerun()
        except Exception as e:
            st.error(f"반영하지 못했습니다. DB는 바뀌지 않았습니다. 이유: {e}")


# ------------------------------------------------------------------ 3. 변경 이력
def page_history():
    st.title("🕘 변경 이력")
    with db.open_db() as conn:
        batches, audit = db.load_history(conn)
    st.subheader("파일 가져오기 기록")
    if batches.empty:
        st.caption("아직 기록이 없습니다.")
    else:
        batches = batches.assign(network_counts=batches["network_counts"].fillna("").map(
            lambda s: counts_text(json.loads(s)) if s else ""))
        batches = batches[["id", "source", "filename", "rows_in_file", "applied_rows", "network_counts",
                           "backup_file", "applied_at"]]
        st.dataframe(batches.rename(columns={"id": "번호", "source": "종류", "filename": "파일", "rows_in_file": "파일 행 수",
                                             "applied_rows": "반영 건수", "network_counts": "네트워크 건수",
                                             "backup_file": "직전 백업", "applied_at": "반영 시각(UTC)"}),
                     hide_index=True, width="stretch")
    st.subheader("자산별 변경 기록")
    if audit.empty:
        st.caption("아직 기록이 없습니다.")
        return
    view = audit.assign(action=audit["action"].map(lambda a: ACTION_LABELS.get(a, a)))
    st.dataframe(view[["id", "batch_id", "asset_id", "action", "source", "reason", "applied_at"]].rename(columns={
        "id": "번호", "batch_id": "가져오기 번호", "asset_id": "자산 ID", "action": "작업", "source": "출처",
        "reason": "사유", "applied_at": "시각(UTC)"}), hide_index=True, width="stretch")
    sel = st.selectbox("변경 전후 자세히 보기", audit["id"].tolist(),
                       format_func=lambda i: f"#{i} | {audit.loc[audit['id'] == i, 'asset_id'].iloc[0]}")
    r = audit.loc[audit["id"] == sel].iloc[0]
    before = json.loads(r["before_json"]) if r["before_json"] else {}
    after = json.loads(r["after_json"]) if r["after_json"] else {}
    rows = [{"항목": LABELS[k], "변경 전": str(before.get(k, "") or ""), "변경 후": str(after.get(k, "") or ""),
             "상태": "변경" if str(before.get(k, "") or "") != str(after.get(k, "") or "") else ""}
            for k in ASSET_FIELDS]
    st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch")


# ------------------------------------------------------------------ 4. 보안그룹 규칙 (로드맵 2단계 D5)
NET_LABELS = {"region": "리전", "group_id": "보안그룹 ID", "group_name": "보안그룹 이름", "vpc_id": "VPC",
              "protocol": "프로토콜", "ports": "포트", "source": "허용 대상", "source_type": "대상 종류",
              "rule_description": "규칙 설명", "eni_count": "붙은 네트워크 카드 수", "collected_at": "수집 반영 시각(UTC)"}


def port_text(r):
    if not r["protocol"]:
        return ""
    if r["protocol"] == "all" or (r["from_port"] in ("", "-1") and r["to_port"] in ("", "-1")):
        return "전체"
    return r["from_port"] if r["from_port"] == r["to_port"] else f"{r['from_port']}-{r['to_port']}"


def page_network():
    st.title("🛡 보안그룹 규칙")
    st.caption("가장 최근 AWS 수집 결과의 인바운드(들어오는) 규칙입니다. 규칙이 없는 줄은 '규칙 없는 보안그룹'입니다. "
               "'인터넷에 열린 포트가 있는 자산' 판단은 다음 단계(3단계)에서 추가합니다.")
    with db.open_db() as conn:
        rules = network.load_security_group_rules(conn)
        enis = pd.read_sql_query("SELECT * FROM network_interfaces ORDER BY region, eni_id", conn).fillna("")
        eips = pd.read_sql_query("SELECT * FROM elastic_ips ORDER BY region, allocation_id", conn).fillna("")
    if rules.empty:
        st.info("아직 수집한 보안그룹이 없습니다. **📥 데이터 가져오기 > AWS 수집 CSV**에서 수집 폴더의 CSV 4개를 함께 올리세요.")
        return
    used = {}
    for ids in enis["security_group_ids"]:
        for g in filter(None, ids.split(";")):
            used[g] = used.get(g, 0) + 1
    rules = rules.assign(ports=rules.apply(port_text, axis=1), eni_count=rules["group_id"].map(lambda g: used.get(g, 0)))
    groups = rules.drop_duplicates(["aws_account_id", "region", "group_id"])

    c = st.columns(4)
    c[0].metric("보안그룹", len(groups))
    c[1].metric("인바운드 규칙", int((rules["protocol"] != "").sum()))
    c[2].metric("어디에도 안 붙은 보안그룹", int((groups["eni_count"] == 0).sum()))
    c[3].metric("네트워크 카드 / 고정 IP", f"{len(enis)} / {len(eips)}")

    f = st.columns([2, 3])
    region = f[0].selectbox("리전", ["전체"] + sorted(rules["region"].unique()))
    text = f[1].text_input("검색", placeholder="보안그룹 이름·ID, 포트, 허용 대상")
    shown = rules if region == "전체" else rules[rules["region"] == region]
    if text.strip():
        t = text.strip().lower()
        shown = shown[shown[["group_id", "group_name", "ports", "source", "rule_description"]]
                      .apply(lambda col: col.str.lower().str.contains(t, regex=False)).any(axis=1)]
    st.dataframe(shown[list(NET_LABELS)].rename(columns=NET_LABELS), hide_index=True, width="stretch")

    with st.expander(f"네트워크 카드(ENI) {len(enis)}개"):
        st.dataframe(enis.drop(columns=["aws_account_id", "batch_id"]), hide_index=True, width="stretch")
    with st.expander(f"고정 IP(탄력적 IP) {len(eips)}개"):
        st.caption("어디에도 안 붙은 고정 IP도 요금이 나옵니다.")
        st.dataframe(eips.drop(columns=["aws_account_id", "batch_id"]), hide_index=True, width="stretch")


{"📋 자산대장": page_assets, "📥 데이터 가져오기": page_import, "🛡 보안그룹 규칙": page_network,
 "🕘 변경 이력": page_history}[page]()
