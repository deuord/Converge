.PHONY: help init rev upgrade down current history sql down-to

# revision 的默认说明，可 make rev m=xxx 覆盖
m = auto

help:
	@echo "make rev m=说明      # 生成迁移脚本"
	@echo "make upgrade          # 建表/升级到最新"
	@echo "make down             # 回退一步"
	@echo "make down-to v=版本号  # 回退到指定版本"
	@echo "make current          # 看当前版本"
	@echo "make history          # 看迁移历史"
	@echo "make sql              # 预览将执行的SQL(不落库)"

init:
	uv run alembic init migrations

rev:
	uv run alembic revision --autogenerate -m "$(m)"

upgrade:
	uv run alembic upgrade head

down:
	uv run alembic downgrade -1

current:
	uv run alembic current

history:
	uv run alembic history

sql:
	uv run alembic upgrade head --sql

down-to:
ifeq ($(v),)
	@echo "v is required, e.g. make down-to v=298c58e5732d"
else
	uv run alembic downgrade $(v)
endif