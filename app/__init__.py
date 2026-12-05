"""Flask 应用工厂。"""
from __future__ import annotations

import os
from pathlib import Path

from flask import Flask

from .db import init_db
from .railway import RailwayService

BASE_DIR = Path(__file__).resolve().parent.parent


def create_app(db_path: str | None = None) -> Flask:
    app = Flask(
        __name__,
        template_folder=str(Path(__file__).resolve().parent / "templates"),
        static_folder=str(Path(__file__).resolve().parent / "static"),
    )
    app.config["DB_PATH"] = db_path
    app.json.ensure_ascii = False

    db_path = db_path or os.environ.get("RAILWAY_DB") or str(BASE_DIR / "data" / "railway.db")
    app.config["DB_PATH"] = db_path

    init_db(db_path)
    app.extensions["railway_service"] = RailwayService(db_path)

    from .web import bp
    app.register_blueprint(bp)
    return app
