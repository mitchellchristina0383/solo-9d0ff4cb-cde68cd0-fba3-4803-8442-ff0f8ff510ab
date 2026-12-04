"""Flask 演练页后端：提供页面、样例数据与 /api/simulate 仿真接口。

启动（本地）：
    pip install -r requirements.txt
    python app.py            # http://127.0.0.1:5000

容器：
    docker compose up --build
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

from flask import Flask, jsonify, render_template, request

import simcore

BASE_DIR = Path(__file__).resolve().parent
SAMPLE_PATH = BASE_DIR / "sample_data.json"

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

app = Flask(__name__)


@app.get("/")
def index():
    return render_template("index.html")


@app.get("/api/health")
def health():
    return jsonify({"ok": True, "engine": "simcore", "header_bytes": simcore.HEADER_BYTES})


@app.get("/api/sample")
def get_sample():
    try:
        data = json.loads(SAMPLE_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:  # pragma: no cover - 部署自检
        app.logger.exception("读取样例数据失败")
        return jsonify({"error": f"样例数据文件损坏：{exc}"}), 500
    return jsonify(data)


@app.post("/api/simulate")
def simulate():
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"error": "请求体必须是 JSON 对象（Content-Type: application/json）"}), 400
    try:
        result = simcore.run_payload(payload)
    except simcore.SimError as exc:
        return jsonify({"error": str(exc)}), 400
    except Exception as exc:  # noqa: BLE001 - 任何意外都以可读错误返回给页面
        app.logger.exception("仿真执行失败")
        return jsonify({"error": f"仿真引擎内部错误：{exc}"}), 500
    return jsonify(result)


if __name__ == "__main__":
    # 容器内默认用 gunicorn（见 Dockerfile / compose）；直接 python app.py 便于本地调试
    app.run(host="0.0.0.0", port=5000, debug=False)
