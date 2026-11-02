from elasticsearch import Elasticsearch
from sqlalchemy import text
from sqlalchemy.engine import Connection
from sqlalchemy.orm import Session


def check_postgresql(session: Session | Connection) -> None:
    session.execute(text("SELECT 1"))


def check_elasticsearch(client: Elasticsearch) -> None:
    if not client.ping():
        raise ConnectionError("Elasticsearch ping failed")
