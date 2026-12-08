# service/runtime.py — 进程内的 Session(运行时状态袋) + 注册表(见 plan §1.4)
# 与 session_service 分工:session_service 管"库里的会话"(CRUD),这里管"进程内存态"
#   (lock / messages 快照 / pending 快照)
# 单进程内共享(同一会话的并发请求拿到同一把锁);多实例部署时要换共享存储,后话
import asyncio
from collections import OrderedDict


class RuntimeSession:
    """运行时的"一个会话":只装进程内存里才存在的状态,不碰数据库。

    数据的家在库里;这里装的三样都是库/进程特有的:
    - lock:     同会话串行锁。并发的第二个回合在此排队(不是报错),否则两个
                回合会交错写 messages、且后写的断点覆盖前一个。锁只管串行,
                不做去重:排队进来的重复提交(双击/重发)会真的再跑一遍
    - messages: 本回合喂 LLM 的上下文快照,回合开始时由 runner 从 message 表
                读入(list_messages),之后每次落库照走 SessionStore —— 库是
                唯一真相,这份副本回合结束就作废,进程崩了也能从库重建
    - pending:  断点快照(等确认/等澄清时的现场),恢复会话时从 session 表
                读入;写回也走 SessionStore.save_pending
    增删改查一律走 store/session_store.py 的 SessionStore,本类不写 CRUD
    """

    def __init__(self, session_id: str):
        # 只引用已存在的会话 id(生成 id 是 SessionStore.create 的活)
        self.session_id = session_id
        self.messages: list[dict] = []
        self.pending: dict | None = None
        self.lock = asyncio.Lock()


_sessions: OrderedDict[str, RuntimeSession] = OrderedDict()
# 最多留多少个会话的运行时状态。超了淘汰最久没用的那个(OrderedDict 首项)。
# 为什么必须有上限:这个字典只增不删的话,每聊一个新会话就永久占一个对象
# (asyncio.Lock + messages 快照),长期运行的单机服务会缓慢泄漏内存。
MAX_SESSIONS = 512


def get_or_create(session_id: str) -> RuntimeSession:
    """按 session_id 取(或建)运行时 Session;库里没有的 id 由 SessionStore.create_session 生成"""
    s = _sessions.get(session_id)
    if s is not None:
        # 命中就挪到末尾 = 标记"刚用过",淘汰时从最久没用的开始
        _sessions.move_to_end(session_id)
        return s
    s = RuntimeSession(session_id)
    _sessions[session_id] = s
    # 淘汰最久没被取过的会话,但**跳过正在持锁的**:
    # move_to_end 只在回合开始(get_or_create)时做一次;回合中 LLM 可能等 30–120s,
    # 期间若有 ≥512 个其他会话被访问,这个正在跑的会话会被挤到 OrderedDict 首部
    # 并被 popitem 淘汰。此后同 session_id 的第二个请求 get_or_create 会新建一个
    # 带新锁的 RuntimeSession → 同一会话两个回合真正并发,消息交错、占位插错位置,
    # 下一轮重建上下文时 tool 消息配对错乱、上游 400。
    # 做法是只在"没被占用"的候选里淘汰;满负载且全部持锁时上限会临时被突破,
    # 这是可接受的(几百个活跃并发远小于泄漏风险),回合结束后它们自然变冷。
    while len(_sessions) > MAX_SESSIONS:
        for old_id, old in _sessions.items():
            if not old.lock.locked():
                del _sessions[old_id]
                break
        else:
            break  # 全在持锁,暂无可淘汰者;下一轮 get_or_create 再试
    return s
