# tests/test_file_tools.py — 文件工具的真实 IO(真 PG 记账 + 临时 workspace 根)
#
# 之前只有 _safe_path 的黑名单/越界测试,写读编辑的正文几乎没跑过:覆盖洞里 39% 就是它。
# 这里把 workspace_root 指到 tmp_path,不碰仓库;# 每条用例自建 session 行(RecentFile 有外键)。
import pytest

from common.workspace import workspace_dir
from config.setting import get_setting
from store.session_store import SessionStore
from tool.file import edit_file, list_dir, list_recent_files, read_file, write_file


@pytest.fixture()
def box(db, monkeypatch, tmp_path):
    cfg = get_setting()
    monkeypatch.setattr(cfg, 'workspace_root', str(tmp_path))
    store = SessionStore(db)
    row = store.create()
    db.commit()
    yield _Box(db, row.session_id, workspace_dir(row.session_id))
    store.delete(row.session_id)
    db.commit()


class _Box:
    def __init__(self, db, sid, root):
        self.db, self.sid, self.root = db, sid, root


def test_write_then_read_roundtrip(box):
    msg = write_file('a/b/hello.txt', '第一行\n第二行', box.db, box.sid)
    assert '已写入文件a/b/hello.txt' in msg
    assert (box.root / 'a/b/hello.txt').read_text(encoding='utf-8') == '第一行\n第二行'
    box.db.commit()
    assert read_file('a/b/hello.txt', box.db, box.sid) == '第一行\n第二行'


def test_write_creates_parent_dirs(box):
    write_file('deep/x/y/z.txt', 'ok', box.db, box.sid)
    assert (box.root / 'deep/x/y/z.txt').exists()


def test_read_rejects_oversize_file(box, monkeypatch):
    monkeypatch.setattr(get_setting(), 'max_read_bytes', 10)
    (box.root / 'big.log').write_text('x' * 100, encoding='utf-8')
    with pytest.raises(ValueError, match='文件过大'):
        read_file('big.log', box.db, box.sid)


def test_write_rejects_oversize_content(box, monkeypatch):
    monkeypatch.setattr(get_setting(), 'max_read_bytes', 10)
    with pytest.raises(ValueError, match='内容过大'):
        write_file('big.txt', 'x' * 100, box.db, box.sid)
    assert not (box.root / 'big.txt').exists()  # 校验在写盘之前


def test_edit_replaces_unique_occurrence(box):
    write_file('c.txt', 'alpha beta alpha2', box.db, box.sid)
    assert '已替换' in edit_file('c.txt', 'beta', 'BETA', box.db, box.sid)
    assert (box.root / 'c.txt').read_text(encoding='utf-8') == 'alpha BETA alpha2'


def test_edit_rejects_missing_and_duplicate_old_str(box):
    write_file('d.txt', 'dup dup', box.db, box.sid)
    with pytest.raises(ValueError, match='找不到'):
        edit_file('d.txt', 'nope', 'x', box.db, box.sid)
    with pytest.raises(ValueError, match='多个匹配'):
        edit_file('d.txt', 'dup', 'x', box.db, box.sid)
    with pytest.raises(ValueError, match='old_str 不能为空'):
        edit_file('d.txt', '', 'x', box.db, box.sid)


def test_edit_rejects_oversize_file_before_reading(box, monkeypatch):
    monkeypatch.setattr(get_setting(), 'max_read_bytes', 10)
    (box.root / 'huge.txt').write_text('y' * 100, encoding='utf-8')
    with pytest.raises(ValueError, match='文件过大'):
        edit_file('huge.txt', 'y', 'z', box.db, box.sid)


def test_list_dir_puts_dirs_first_and_truncates(box):
    for i in range(205):
        (box.root / f'f{i:03d}.txt').write_text('x', encoding='utf-8')
    (box.root / 'zd').mkdir()
    out = list_dir(box.sid, '.')
    assert out.splitlines()[0].startswith('.（共206项,目录在前）')
    assert out.splitlines()[1] == 'zd/'  # 目录排在文件前面
    assert '只显示前200' in out
    assert len(out.splitlines()) == 1 + 200 + 1


def test_list_dir_reports_missing_and_not_a_dir(box):
    assert list_dir(box.sid, 'nope') == '路径不存在:nope'
    write_file('one.txt', 'x', box.db, box.sid)
    assert list_dir(box.sid, 'one.txt') == '不是目录:one.txt'


def test_recent_files_newest_first_and_limited(box):
    write_file('r1.txt', 'x', box.db, box.sid)
    write_file('r2.txt', 'x', box.db, box.sid)
    box.db.commit()
    out = list_recent_files(box.db, box.sid, limit=5)
    assert '最近访问（2 条' in out
    assert out.index('r2.txt') < out.index('r1.txt')
    assert list_recent_files(box.db, 'no-such-session') == '暂无最近访问记录'

