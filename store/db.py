from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from config.setting import get_setting

# engine = 连接池,管理着若干条到 PostgreSQL 的真实连接,复用它,别每次重连
engine = create_engine(get_setting().database_url,pool_pre_ping=True)

SessionLocal = sessionmaker(expire_on_commit=False, autoflush=False, bind=engine)

def ping():
    with engine.connect() as conn:
        conn.execute(text("SELECT 1"))

def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()