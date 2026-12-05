"""Gunicorn / WSGI 入口：docker compose 与本地均可使用。"""
from app import create_app

app = create_app()
