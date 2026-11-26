"""Flask application: mileage overlap review before road-inspection ingest."""

from __future__ import annotations

import csv
import io
import os
import secrets
import sqlite3
from pathlib import Path

from flask import (
    Flask,
    abort,
    flash,
    g,
    redirect,
    render_template,
    request,
    send_file,
    session,
    url_for,
)

from . import service
from .db import connect, init_db, now_iso
from .rules import format_distance, parse_distance

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_DB = BASE_DIR.parent / "data" / "road_ingest.sqlite3"
MAX_UPLOAD_BYTES = 8 * 1024 * 1024


def resolve_secret_key(db_path: str) -> str:
    """Stable secret across restarts and gunicorn workers.

    ``SECRET_KEY`` wins.  Otherwise generate one next to the database and
    persist it (0600), so sessions survive restarts and multiple workers
    agree.  The atomic hard-link avoids a half-written key being read by a
    sibling worker.
    """
    env = os.environ.get("SECRET_KEY")
    if env:
        return env
    path = Path(db_path).parent / ".secret_key"
    try:
        stored = path.read_text(encoding="ascii").strip()
        if stored:
            return stored
    except FileNotFoundError:
        pass
    key = secrets.token_hex(32)
    tmp = path.with_name(f".secret_key.{os.getpid()}.tmp")
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="ascii") as handle:
            handle.write(key)
        try:
            os.link(tmp, path)
        except FileExistsError:
            pass
    finally:
        try:
            tmp.unlink()
        except FileNotFoundError:
            pass
    return path.read_text(encoding="ascii").strip() or key


def create_app(test_config: dict | None = None) -> Flask:
    app = Flask(__name__)
    database = os.environ.get("DATABASE_PATH", str(DEFAULT_DB))
    app.config.update(
        SECRET_KEY=os.environ.get("SECRET_KEY") or "placeholder",
        DATABASE=database,
        MAX_CONTENT_LENGTH=MAX_UPLOAD_BYTES,
        SAMPLE_CSV=str(BASE_DIR / "samples" / "sample_segments.csv"),
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        TESTING=False,
    )
    explicit_secret = "SECRET_KEY" in (test_config or {})
    if test_config:
        app.config.update(test_config)

    init_db(app.config["DATABASE"])
    if not os.environ.get("SECRET_KEY") and not explicit_secret:
        app.config["SECRET_KEY"] = resolve_secret_key(app.config["DATABASE"])

    def get_db() -> sqlite3.Connection:
        if "db" not in g:
            g.db = connect(app.config["DATABASE"])
        return g.db

    @app.teardown_appcontext
    def close_db(_exc: BaseException | None) -> None:
        db = g.pop("db", None)
        if db is not None:
            db.close()

    def csrf_token() -> str:
        token = session.get("_csrf")
        if not token:
            token = secrets.token_urlsafe(32)
            session["_csrf"] = token
        return token

    @app.before_request
    def verify_csrf():
        if request.method == "POST":
            sent = request.form.get("csrf_token", "")
            expected = session.get("_csrf", "")
            if not expected or not secrets.compare_digest(sent, expected):
                abort(400, description="表单令牌缺失或过期，请刷新页面后重试。")

    @app.context_processor
    def inject_csrf():
        return {"csrf_token": csrf_token}

    @app.errorhandler(400)
    def bad_request(exc):
        return (
            render_template(
                "error.html",
                title="请求无效",
                message=getattr(exc, "description", "请求无效。"),
            ),
            400,
        )

    @app.errorhandler(500)
    def internal_error(_exc):
        # In tests/debug the exception still propagates, which is what the
        # atomicity tests rely on.  In production the transaction has already
        # rolled back by the time we get here.
        return (
            render_template(
                "error.html",
                title="操作失败，整批已回滚",
                message="服务器处理时出错，本次改动没有写入任何数据，请重试。",
            ),
            500,
        )

    @app.errorhandler(413)
    def too_large(_exc):
        return (
            render_template(
                "error.html",
                title="文件过大",
                message=f"上传文件超过 {MAX_UPLOAD_BYTES // (1024 * 1024)} MB 限制。",
            ),
            413,
        )

    @app.get("/")
    def index():
        db = get_db()
        stats = service.summary(db)
        batches = db.execute("SELECT * FROM batches ORDER BY id DESC LIMIT 10").fetchall()
        return render_template(
            "index.html",
            stats=stats,
            batches=batches,
            sample_exists=Path(app.config["SAMPLE_CSV"]).is_file(),
        )

    def run_import(data: bytes, filename: str):
        try:
            rows = service.parse_csv_bytes(data)
            result = service.import_rows(get_db(), rows, filename=filename)
        except service.ImportValidationError as exc:
            return (
                render_template(
                    "import_errors.html",
                    title="CSV 校验未通过",
                    errors=exc.errors,
                    filename=filename,
                ),
                400,
            )
        except sqlite3.IntegrityError as exc:  # pragma: no cover - defensive
            app.logger.exception("import integrity error")
            return (
                render_template(
                    "error.html",
                    title="写入失败，整批已回滚",
                    message=f"数据库约束拒绝本次导入：{exc}",
                ),
                409,
            )
        return render_template(
            "import_result.html",
            title="导入成功",
            result=result,
            filename=filename,
        )

    @app.post("/import")
    def import_csv():
        upload = request.files.get("file")
        if upload is None or not upload.filename:
            flash("请选择要上传的 CSV 文件。", "error")
            return redirect(url_for("index"))
        data = upload.read(MAX_UPLOAD_BYTES + 1)
        if len(data) > MAX_UPLOAD_BYTES:
            flash(f"文件超过 {MAX_UPLOAD_BYTES // (1024 * 1024)} MB 限制。", "error")
            return redirect(url_for("index"))
        return run_import(data, upload.filename)

    @app.post("/sample/import")
    def import_sample():
        path = Path(app.config["SAMPLE_CSV"])
        if not path.is_file():
            flash("样例文件不存在。", "error")
            return redirect(url_for("index"))
        return run_import(path.read_bytes(), f"样例：{path.name}")

    @app.get("/pairs")
    def pairs():
        db = get_db()
        status = request.args.get("status") or ""
        section = (request.args.get("section") or "").strip()
        lane = (request.args.get("lane") or "").strip()
        rows = service.list_pairs(db, status or None, section or None, lane or None)
        sections = [
            row["road_section"]
            for row in db.execute(
                "SELECT DISTINCT road_section FROM segments ORDER BY road_section"
            )
        ]
        lanes = [
            row["lane"]
            for row in db.execute("SELECT DISTINCT lane FROM segments ORDER BY lane")
        ]
        return render_template(
            "pairs.html",
            pairs=rows,
            stats=service.summary(db),
            status=status,
            section=section,
            lane=lane,
            sections=sections,
            lanes=lanes,
        )

    def keep_filters() -> dict[str, str]:
        kept: dict[str, str] = {}
        for name in ("status", "section", "lane"):
            value = request.form.get(name) or request.args.get(name)
            if value:
                kept[name] = value
        return kept

    @app.post("/pairs/<pair_uid>/decide")
    def decide(pair_uid: str):
        action = request.form.get("action", "")
        expected_state = request.form.get("expected_state") or None
        try:
            outcome = service.decide_pair(
                get_db(), pair_uid, action, expected_state=expected_state
            )
        except service.StalePairError as exc:
            flash(str(exc), "error")
        except ValueError as exc:
            flash(str(exc), "error")
        else:
            if outcome.get("already"):
                flash("该认定已是最新状态，无需重复提交。", "info")
            elif action == "confirm":
                flash("已认定为复拍。", "success")
            else:
                flash("已撤回复拍认定，该对重新进入待认定。", "success")
        return redirect(url_for("pairs", **keep_filters()))

    @app.get("/download")
    def download():
        rows = service.export_segments(get_db())
        buffer = io.StringIO()
        writer = csv.writer(buffer, lineterminator="\r\n")
        writer.writerow(["片段号", "路段", "车道", "起始米数", "终止米数"])
        for row in rows:
            writer.writerow(
                [
                    row["segment_no"],
                    row["road_section"],
                    row["lane"],
                    row["start_m"],
                    row["end_m"],
                ]
            )
        payload = ("﻿" + buffer.getvalue()).encode("utf-8")
        stamp = now_iso().replace(":", "").replace("-", "")
        return send_file(
            io.BytesIO(payload),
            mimetype="text/csv; charset=utf-8",
            as_attachment=True,
            download_name=f"ingest_{stamp}.csv",
        )

    @app.get("/history")
    def history():
        db = get_db()
        decisions = db.execute(
            "SELECT * FROM decisions ORDER BY id DESC LIMIT 200"
        ).fetchall()
        batches = db.execute("SELECT * FROM batches ORDER BY id DESC LIMIT 100").fetchall()
        return render_template("history.html", decisions=decisions, batches=batches)

    @app.get("/segments")
    def segments():
        db = get_db()
        rows = db.execute(
            "SELECT * FROM segments ORDER BY road_section, lane,"
            " CAST(start_m AS REAL), segment_no"
        ).fetchall()
        blocked_nos = {
            row["no"]
            for row in db.execute(
                "SELECT a_no AS no FROM pairs WHERE state = 'pending'"
                " UNION SELECT b_no FROM pairs WHERE state = 'pending'"
            )
        }
        lengths = {
            row["segment_no"]: format_distance(
                parse_distance(row["end_m"]) - parse_distance(row["start_m"])
            )
            for row in rows
        }
        return render_template(
            "segments.html", segments=rows, lengths=lengths, blocked_nos=blocked_nos
        )

    @app.get("/sample.csv")
    def sample_csv():
        path = Path(app.config["SAMPLE_CSV"])
        if not path.is_file():
            return "样例文件不存在", 404
        return send_file(
            path,
            mimetype="text/csv; charset=utf-8",
            as_attachment=True,
            download_name="sample_segments.csv",
        )

    @app.get("/healthz")
    def healthz():
        get_db().execute("SELECT 1").fetchone()
        return {"ok": True}

    return app


if __name__ == "__main__":  # pragma: no cover
    create_app().run(
        host="0.0.0.0", port=int(os.environ.get("PORT", "8000")), debug=False
    )
