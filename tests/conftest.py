"""테스트 공통 준비물.

- 모든 테스트는 pytest가 만들어 주는 임시 폴더의 DB만 사용합니다. (실제 data/assetscope.db는 열지 않음)
- 테스트용 파일은 tests/fixtures/ 에 있습니다. 시나리오와 기대 결과는 설계 문서를 따릅니다.
  1) register_v1 → 2) aws_round1 → 3) register_v2 → 4) aws_round2 (4단계는 케이스 22에서 직접 실행)
"""
from pathlib import Path

import pytest

from assetscope import db, importer, register
from assetscope.fields import STATUS_CHANGE, STATUS_CHECK, STATUS_NEW, STATUS_SAME

FIXTURES = Path(__file__).parent / "fixtures"


# ---------------------------------------------------------------- 도우미
def read_fixture(name):
    """tests/fixtures/의 파일을 앱이 파일을 올릴 때와 같은 방식으로 읽습니다."""
    path = FIXTURES / name
    return importer.read_upload(path.read_bytes(), path.name)


def read_text(text, filename="inline.csv", encoding="utf-8"):
    """테스트 코드 안에서 만든 작은 csv 글을 파일처럼 읽습니다."""
    return importer.read_upload(text.encode(encoding), filename)


def by_asset(proposals):
    """{자산 ID: 상태}. 자산 ID가 정해지지 않은 제안은 빠집니다."""
    return {p["asset_id"]: p["status"] for p in proposals if p["asset_id"]}


def import_excel(conn, name):
    """엑셀 자산대장 파일을 비교한 뒤 신규·변경 항목을 모두 반영합니다."""
    df = read_fixture(name)
    proposals = importer.classify_excel(df, db.load_assets(conn))
    g = importer.group_by_status(proposals)
    decisions = register.plan_decisions("EXCEL", g[STATUS_NEW] + g[STATUS_CHANGE], [], g[STATUS_SAME])
    return register.apply_batch(conn, "EXCEL", name, len(df), decisions)


def import_aws(conn, name):
    """AWS CSV를 비교한 뒤 신규·변경·동일을 반영하고,
    '확인 필요' 항목은 첫 번째 후보 자산에 연결합니다. (사람이 '기존 자산에 연결'을 고른 것과 같음)"""
    df = read_fixture(name)
    proposals, not_seen = importer.classify_aws(df, db.load_assets(conn))
    g = importer.group_by_status(proposals)
    checks = [{"proposal": p, "action": "link", "target": p["candidates"][0]} for p in g[STATUS_CHECK]]
    decisions = register.plan_decisions("AWS", g[STATUS_NEW] + g[STATUS_CHANGE], checks, g[STATUS_SAME])
    return register.apply_batch(conn, "AWS", name, len(df), decisions, not_seen)


# ---------------------------------------------------------------- 공통 준비물 (fixture)
@pytest.fixture(autouse=True)
def _never_touch_real_db(tmp_path, monkeypatch):
    """안전장치: 혹시 DB 경로를 빠뜨린 코드가 있어도 기본 DB가 임시 폴더를 가리키게 합니다."""
    monkeypatch.setenv("ASSETSCOPE_DB", str(tmp_path / "default_should_not_be_used.db"))


@pytest.fixture
def conn(tmp_path):
    """빈 임시 DB 연결."""
    with db.open_db(tmp_path / "test.db") as c:
        yield c


@pytest.fixture
def after_v1(conn):
    """1단계까지 반영한 DB: register_v1"""
    import_excel(conn, "register_v1.csv")
    return conn


@pytest.fixture
def after_round1(after_v1):
    """2단계까지 반영한 DB: register_v1 → aws_round1"""
    import_aws(after_v1, "aws_round1.csv")
    return after_v1


@pytest.fixture
def after_v2(after_round1):
    """3단계까지 반영한 DB: register_v1 → aws_round1 → register_v2"""
    import_excel(after_round1, "register_v2.csv")
    return after_round1
