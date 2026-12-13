.PHONY: help upgrade rev down down-to current history sql test cov eval

# 真正的实现在 migrate.py（跨平台），这里只做兼容壳，
# 让 mac/Linux 用户和 README 里的 make <target> 习惯继续可用。
# Windows 不用装 make，直接：uv run python migrate.py <command>

# revision 的默认说明，可用 make rev m=xxx 覆盖
m = auto

help:
	@echo "make rev m=说明      # 生成迁移脚本"
	@echo "make upgrade          # 建表/升级到最新"
	@echo "make down             # 回退一步"
	@echo "make down-to v=版本号  # 回退到指定版本"
	@echo "make current          # 看当前版本"
	@echo "make history          # 看迁移历史"
	@echo "make sql              # 预览将执行的SQL(不落库)"
	@echo "make test             # 跑测试"
	@echo "make cov              # 跑测试 + 覆盖率"
	@echo "make eval             # 跑 Eval 任务集(20 条,会真调模型)"

upgrade:
	uv run python migrate.py upgrade

rev:
	uv run python migrate.py rev -m "$(m)"

down:
	uv run python migrate.py down

current:
	uv run python migrate.py current

history:
	uv run python migrate.py history

sql:
	uv run python migrate.py sql

test:
	uv run pytest -q

cov:
	uv run pytest -q --cov --cov-report=term-missing

# 会真调模型、真花钱(约 0.02 元/轮),所以不挂进 CI
eval:
	uv run python -m evals.runner --temperature 0

down-to:
ifeq ($(v),)
	@echo "v is required, e.g. make down-to v=298c58e5732d"
else
	uv run python migrate.py down $(v)
endif
