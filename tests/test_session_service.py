# tests/test_session_service.py — SessionService 业务层测试(真 PG,连不上自动跳过)
import pytest

from common.pagination import PageQuery
from common.response import AppError
from service.session import SessionService
from store.session_store import SessionStore


def test_list_sessions_default_order_and_page(db):
    svc = SessionService(db)
    rows = [svc.create() for _ in range(3)]
    db.commit()
    try:
        items, total = svc.list(PageQuery(page=1, page_size=2))
        assert total >= 3
        assert len(items) == 2
        ids = [s.session_id for s in rows]
        assert set(ids) <= {s.session_id for s in items} | {
            s.session_id for s in svc.list(PageQuery(page=2, page_size=2))[0]
        }
    finally:
        for r in rows:
            svc.delete(r.session_id)
        db.commit()


def test_list_sessions_multi_field_sort(db):
    svc = SessionService(db)
    row = svc.create()
    db.commit()
    try:
        items, total = svc.list(PageQuery(page=1, page_size=10, sort="updated_at:desc,created_at:asc"))
        assert total >= 1 and row.session_id in [s.session_id for s in items]
    finally:
        svc.delete(row.session_id)
        db.commit()


def test_list_sessions_invalid_sort_raises_400(db):
    with pytest.raises(AppError) as e:
        SessionService(db).list(PageQuery(page=1, page_size=10, sort="evil_column:desc"))
    assert e.value.code == 400


def test_delete_missing_session_raises_404(db):
    with pytest.raises(AppError) as e:
        SessionService(db).delete("no-such-id")
    assert e.value.code == 404


def test_list_sessions_bump_on_append(db):
    # 列表语义:updated_at = 最后有消息的时间 —— 往旧会话追加消息后,它要浮到最前
    svc = SessionService(db)
    old, new = svc.create(), svc.create()
    SessionStore(db).append_message(None, old.session_id, role="user", content="顶到最前")
    db.commit()
    try:
        items, _ = svc.list(PageQuery(page=1, page_size=10))
        assert [s.session_id for s in items[:2]] == [old.session_id, new.session_id]
    finally:
        for r in (old, new):
            svc.delete(r.session_id)
        db.commit()


def test_list_messages_pagination(db):
    svc = SessionService(db)
    row = svc.create()
    for i in range(5):
        SessionStore(db).append_message(None, row.session_id, role="user", content=f"m{i}")
    db.commit()
    try:
        items, total = svc.list_messages(row.session_id, PageQuery(page=2, page_size=2))
        assert total == 5
        assert [m.content for m in items] == ["m2", "m3"]  # seq 升序
    finally:
        svc.delete(row.session_id)
        db.commit()
