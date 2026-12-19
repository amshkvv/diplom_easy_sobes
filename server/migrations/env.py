import os
from alembic import context
from sqlalchemy import engine_from_config, pool
from dotenv import load_dotenv
from database import Base
import models  # noqa: F401
import mock_interview  # noqa: F401
import resume_store  # noqa: F401
import catalog  # noqa: F401
import interview_rubrics  # noqa: F401
import vacancy_preparation  # noqa: F401
import training_quiz  # noqa: F401
import code_review_attempts  # noqa: F401
import interview_reassessment  # noqa: F401
import activity_events  # noqa: F401
import skill_profiles  # noqa: F401
import career_data  # noqa: F401
import password_recovery  # noqa: F401

load_dotenv()
config = context.config
config.set_main_option('sqlalchemy.url', os.getenv('DATABASE_URL', 'postgresql+psycopg://localhost/easy_sobes').replace('%', '%%'))
target_metadata = Base.metadata

def run_migrations_offline():
    context.configure(url=config.get_main_option('sqlalchemy.url'), target_metadata=target_metadata, literal_binds=True, dialect_opts={'paramstyle': 'named'})
    with context.begin_transaction(): context.run_migrations()

def run_migrations_online():
    connectable = engine_from_config(config.get_section(config.config_ini_section), prefix='sqlalchemy.', poolclass=pool.NullPool)
    with connectable.connect() as connection:
        context.configure(connection=connection, target_metadata=target_metadata)
        with context.begin_transaction(): context.run_migrations()

if context.is_offline_mode(): run_migrations_offline()
else: run_migrations_online()
