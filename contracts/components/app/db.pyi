from psycopg.rows import DictRow
import psycopg
async def connect() -> psycopg.AsyncConnection[DictRow]:
    ...
