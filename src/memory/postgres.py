import logging
import re
from typing import Optional
from urllib.parse import quote

from psycopg_pool import AsyncConnectionPool
from psycopg.rows import dict_row
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.store.postgres import AsyncPostgresStore

from core.settings import settings

logger = logging.getLogger(__name__)


class PostgresConnectionManager:
    """Singleton class to manage PostgreSQL connection pool and related components"""
    
    _instance = None
    
    def __new__(cls):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
            cls._instance.initialized = False
        return cls._instance
    
    def __init__(self):
        if not self.initialized:
            self.pool: Optional[AsyncConnectionPool] = None
            self.saver: Optional[AsyncPostgresSaver] = None
            self.store: Optional[AsyncPostgresStore] = None
            self.initialized = True
    
    def get_connection_string(self) -> str:
        """Build PostgreSQL connection string"""
        if settings.POSTGRES_PASSWORD is None:
            raise ValueError("POSTGRES_PASSWORD is not set")

        encoded_password = quote(settings.POSTGRES_PASSWORD.get_secret_value(), safe='')

        return (
            f"postgresql://{settings.POSTGRES_USER}:"
            f"{encoded_password}@"
            f"{settings.POSTGRES_HOST}:{settings.POSTGRES_PORT}/"
            f"{settings.POSTGRES_DB}?sslmode={settings.POSTGRES_SSLMODE}"
        )
    
    async def setup(self):
        """Initialize connection pool and related components"""
        if self.pool is not None:
            logger.warning("Connection pool already initialized")
            return
        
        validate_postgres_config()
        conn_string = self.get_connection_string()
        
        logger.info("Initializing PostgreSQL connection pool...")

        # Connection pool configuration
        schema = _schema_name()
        connection_kwargs = {
            "autocommit": True,
            "row_factory": dict_row,
            # Supabase's connection pooler (Supavisor) in transaction mode can hand
            # each statement to a different backend, which breaks server-side
            # prepared statements. Disabling them is harmless on a direct or
            # session-mode connection, so it's safe whichever endpoint is used.
            "prepare_threshold": None,
            # Unqualified table names (all of LangGraph's) resolve to our schema only.
            "options": f"-c search_path={schema}",
            # Add connection health check parameters
            "keepalives": 1,
            "keepalives_idle": 30,
            "keepalives_interval": 10,
            "keepalives_count": 5,
        }

        # Create connection pool - use open=False to avoid deprecation warning
        self.pool = AsyncConnectionPool(
            conninfo=conn_string,
            min_size=2,
            max_size=10,
            timeout=30.0,
            max_lifetime=3600.0,  # 1 hour (increased from 5 minutes)
            max_idle=600.0,  # 10 minutes (increased from 60 seconds)
            kwargs=connection_kwargs,
            open=False,  # Don't open connection pool in constructor
            # Add connection check callback
            check=AsyncConnectionPool.check_connection,
        )
        
        # Explicitly open connection pool
        await self.pool.open()
        
        # Initialize saver and store
        self.saver = AsyncPostgresSaver(self.pool)
        self.store = AsyncPostgresStore(self.pool)

        # Set up database tables
        # Note: Skip setup if tables already exist and user lacks CREATE permission
        try:
            async with self.pool.connection() as conn:
                await conn.execute(f'CREATE SCHEMA IF NOT EXISTS "{schema}"')
            await self.saver.setup()
            await self.store.setup()
            logger.info("Database tables setup completed")
        except Exception as e:
            if "permission denied" in str(e).lower():
                logger.warning("Skipping table setup (user lacks CREATE permission, checking if tables exist)")
                # Verify required tables exist
                async with self.pool.connection() as conn:
                    async with conn.cursor() as cur:
                        await cur.execute("""
                            SELECT COUNT(*) as count FROM information_schema.tables
                            WHERE table_schema = %s
                            AND table_name IN ('checkpoints', 'checkpoint_migrations', 'checkpoint_writes', 'checkpoint_blobs', 'store', 'store_migrations')
                        """, (schema,))
                        result = await cur.fetchone()
                        count = result['count']
                        if count >= 6:
                            logger.info(f"✓ Verified {count}/6 required tables exist, proceeding without setup")
                        else:
                            raise ValueError(f"Only {count}/6 required tables exist, but cannot create missing tables due to insufficient permissions")
            else:
                raise
        
        logger.info("PostgreSQL connection pool initialized successfully")
    
    async def cleanup(self):
        """Clean up connection pool"""
        if self.pool:
            logger.info("Closing PostgreSQL connection pool...")
            await self.pool.close()
            self.pool = None
            self.saver = None
            self.store = None
            logger.info("PostgreSQL connection pool closed")
    
    def get_saver(self) -> AsyncPostgresSaver:
        """Get saver instance"""
        if self.saver is None:
            raise RuntimeError("Connection pool not initialized. Call setup() first.")
        return self.saver
    
    def get_store(self) -> AsyncPostgresStore:
        """Get store instance"""
        if self.store is None:
            raise RuntimeError("Connection pool not initialized. Call setup() first.")
        return self.store


def _schema_name() -> str:
    """The configured schema, validated: it's interpolated into DDL and search_path."""
    schema = settings.POSTGRES_SCHEMA
    if not re.fullmatch(r"[a-z_][a-z0-9_]{0,62}", schema or ""):
        raise ValueError(f"POSTGRES_SCHEMA must be a lowercase SQL identifier, got {schema!r}")
    return schema


# Keep original functions for backward compatibility
def validate_postgres_config() -> None:
    """Validate PostgreSQL configuration"""
    required_vars = [
        "POSTGRES_USER",
        "POSTGRES_PASSWORD", 
        "POSTGRES_HOST",
        "POSTGRES_PORT",
        "POSTGRES_DB",
    ]
    
    missing = [var for var in required_vars if not getattr(settings, var, None)]
    if missing:
        raise ValueError(
            f"Missing required PostgreSQL configuration: {', '.join(missing)}. "
            "These environment variables must be set to use PostgreSQL persistence."
        )


def get_postgres_connection_string() -> str:
    """Build and return the PostgreSQL connection string from settings."""
    # Use connection manager's method
    return pg_manager.get_connection_string()


# Global connection manager instance
pg_manager = PostgresConnectionManager()


def get_postgres_saver():
    """Get PostgreSQL saver (maintain backward compatibility)"""
    return pg_manager.get_saver()


def get_postgres_store():
    """Get PostgreSQL store (maintain backward compatibility)"""
    return pg_manager.get_store()