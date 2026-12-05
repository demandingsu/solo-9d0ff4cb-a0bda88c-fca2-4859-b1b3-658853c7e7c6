"""本地直接运行：python -m app （容器默认走 gunicorn wsgi:app）。"""
import os

from . import create_app

app = create_app()

if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8000"))
    app.run(host="0.0.0.0", port=port, threaded=True, debug=False)
