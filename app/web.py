import os
import json
import yaml
from flask import Flask, render_template_string, redirect, url_for
from app.models.database import KickDB

app = Flask(__name__)

INDEX_TEMPLATE = """
<!DOCTYPE html>
<html>
<head>
    <title>KickArr Dashboard</title>
    <meta http-equiv="refresh" content="30">
    <style>
        body { font-family: sans-serif; max-width: 1200px; margin: 2rem auto; padding: 0 1rem; background: #f4f4f9; }
        h1 { color: #333; border-bottom: 2px solid #53e07d; padding-bottom: 0.5rem; }
        table { width: 100%; border-collapse: collapse; margin-top: 1rem; background: white; box-shadow: 0 1px 3px rgba(0,0,0,0.1); }
        th, td { text-align: left; padding: 0.75rem; border-bottom: 1px solid #eee; }
        th { background-color: #f8f9fa; font-weight: 600; color: #555; }
        tr:hover { background: #fcfcfc; }
        .status-completed { color: #28a745; font-weight: bold; }
        .status-failed { color: #dc3545; font-weight: bold; }
        .status-downloading, .status-streaming, .status-uploading { color: #fd7e14; font-weight: bold; animation: pulse 1.5s infinite; }
        .status-pending { color: #6c757d; }
        @keyframes pulse { 0% { opacity: 1; } 50% { opacity: 0.6; } 100% { opacity: 1; } }
        .res-badge { display: inline-block; padding: 0.15rem 0.5rem; border-radius: 0.3rem; font-size: 0.85rem; margin: 0.1rem; }
        .res-main { background: #e3f2fd; color: #1565c0; }
        .res-audio { background: #e8f5e9; color: #2e7d32; }
        .progress { width: 100px; background: #eee; border-radius: 0.25rem; height: 0.5rem; margin-top: 0.25rem; }
        .progress-bar { background: #53e07d; height: 100%; border-radius: 0.25rem; }
        .btn { padding: 0.25rem 0.6rem; border: 1px solid #53e07d; background: white; color: #1565c0; border-radius: 0.25rem; cursor: pointer; text-decoration: none; font-size: 0.85rem; }
        .btn:hover { background: #e3f2fd; }
        .btn-danger { border-color: #dc3545; color: #dc3545; }
        .btn-danger:hover { background: #fdecea; }
        .mono { font-family: monospace; font-size: 0.8rem; }
    </style>
</head>
<body>
    <h1>KickArr Dashboard</h1>
    <p><a href="/" class="btn">Refresh</a></p>
    <table>
        <thead>
            <tr>
                <th>Streamer</th>
                <th>Title</th>
                <th>Status</th>
                <th>Resolutions</th>
                <th>Attempts</th>
                <th>Added At</th>
                <th>Actions</th>
            </tr>
        </thead>
        <tbody>
            {% for vod in vods %}
            <tr>
                <td>{{ vod.streamer }}</td>
                <td><a href="{{ url_for('detail', vod_id=vod.id) }}">{{ vod.title }}</a></td>
                <td class="status-{{ vod.status }}">{{ vod.status|upper }}</td>
                <td>
                    {% for kind, info in vod.resolutions.items() %}
                        <span class="res-badge res-{{ 'audio' if kind.endswith('-audio') else 'main' }}">{{ kind }}</span>
                    {% else %}
                        <span class="res-badge res-main">—</span>
                    {% endfor %}
                </td>
                <td>{{ vod.attempts or 0 }}</td>
                <td>{{ vod.created_at }}</td>
                <td>
                    {% if vod.status == 'failed' %}
                        <a href="{{ url_for('detail', vod_id=vod.id) }}" class="btn btn-danger">Retry</a>
                    {% endif %}
                </td>
            </tr>
            {% endfor %}
        </tbody>
    </table>
</body>
</html>
"""

DETAIL_TEMPLATE = """
<!DOCTYPE html>
<html>
<head>
    <title>KickArr — {{ vod.title }}</title>
    <meta http-equiv="refresh" content="15">
    <style>
        body { font-family: sans-serif; max-width: 1200px; margin: 2rem auto; padding: 0 1rem; background: #f4f4f9; }
        h1 { color: #333; border-bottom: 2px solid #53e07d; padding-bottom: 0.5rem; }
        .back { display: inline-block; margin-bottom: 1rem; color: #53e07d; text-decoration: none; }
        .back:hover { text-decoration: underline; }
        table { width: 100%; border-collapse: collapse; margin-top: 1rem; background: white; box-shadow: 0 1px 3px rgba(0,0,0,0.1); }
        th, td { text-align: left; padding: 0.75rem; border-bottom: 1px solid #eee; }
        th { background-color: #f8f9fa; font-weight: 600; color: #555; }
        tr:hover { background: #fcfcfc; }
        .status-completed { color: #28a745; font-weight: bold; }
        .status-failed { color: #dc3545; font-weight: bold; }
        .status-downloading, .status-streaming, .status-uploading { color: #fd7e14; font-weight: bold; animation: pulse 1.5s infinite; }
        .status-pending { color: #6c757d; }
        @keyframes pulse { 0% { opacity: 1; } 50% { opacity: 0.6; } 100% { opacity: 1; } }
        .res-card { border: 1px solid #ddd; border-radius: 0.5rem; margin: 1rem 0; background: white; overflow: hidden; }
        .res-header { background: #f8f9fa; padding: 0.75rem 1rem; font-weight: 600; border-bottom: 1px solid #ddd; }
        .res-body { padding: 1rem; }
        .progress { width: 200px; background: #eee; border-radius: 0.25rem; height: 0.6rem; display: inline-block; margin-right: 0.5rem; vertical-align: middle; }
        .progress-bar { background: #53e07d; height: 100%; border-radius: 0.25rem; }
        .seg-table { width: 100%; margin-top: 0.5rem; font-size: 0.9rem; }
        .seg-table th { padding: 0.4rem; }
        .seg-table td { padding: 0.4rem; }
        .meta { font-size: 0.85rem; color: #666; }
        .btn { padding: 0.25rem 0.6rem; border: 1px solid #53e07d; background: white; color: #1565c0; border-radius: 0.25rem; cursor: pointer; text-decoration: none; font-size: 0.85rem; margin-right: 0.5rem; }
        .btn:hover { background: #e3f2fd; }
        .btn-danger { border-color: #dc3545; color: #dc3545; }
        .btn-danger:hover { background: #fdecea; }
        .mono { font-family: monospace; font-size: 0.8rem; word-break: break-all; }
        .audio-path { color: #2e7d32; font-weight: bold; }
    </style>
</head>
<body>
    <a href="/" class="back">← Back to dashboard</a>
    <h1>{{ vod.title }}</h1>
    <p class="meta"><strong>VOD ID:</strong> {{ vod.id }} &nbsp;|&nbsp; <strong>Streamer:</strong> {{ vod.streamer }} &nbsp;|&nbsp; <strong>URL:</strong> <a href="{{ vod.url }}" target="_blank">{{ vod.url }}</a></p>
    <p class="meta"><strong>Status:</strong> <span class="status-{{ vod.status }}">{{ vod.status|upper }}</span> &nbsp;|&nbsp; <strong>Attempts:</strong> {{ vod.attempts or 0 }} &nbsp;|&nbsp; <strong>Added:</strong> {{ vod.created_at }}</p>
    {% if vod.last_error %}
        <p style="color: #dc3545;"><strong>Last error:</strong> <span class="mono">{{ vod.last_error }}</span></p>
    {% endif %}
    {% if vod.audio_path %}
        <p class="meta"><strong>Audio path:</strong> <span class="audio-path mono">{{ vod.audio_path }}</span></p>
    {% endif %}

    <h2>Resolutions</h2>
    {% for kind, info in vod.resolutions.items() %}
    <div class="res-card">
        <div class="res-header">{{ kind }} — {{ info.segment_count }} segment(s) — {{ "%.1f"|format(info.total_bytes / (1024*1024)) }} MiB</div>
        <div class="res-body">
            <p class="meta"><strong>Backend:</strong> {{ info.archive.backend }} &nbsp;|&nbsp; <strong>Message:</strong> {% if info.archive.message_url %}<a href="{{ info.archive.message_url }}" target="_blank">{{ info.archive.message_id }}</a>{% else %}{% if info.archive.message_id %}{{ info.archive.message_id }}{% else %}—{% endif %}{% endif %}</p>
            {% if info.segments %}
            <table class="seg-table">
                <thead>
                    <tr><th>#</th><th>Message ID</th><th>Size</th><th>URL</th></tr>
                </thead>
                <tbody>
                    {% for seg in info.segments %}
                    <tr>
                        <td>{{ seg.segment_index }}</td>
                        <td>{{ seg.message_id }}</td>
                        <td>{{ "%.1f"|format((seg.metadata | from_json).get('size_bytes', 0) / 1024) }} KiB</td>
                        <td><a href="{{ seg.message_url }}" target="_blank" class="mono">link</a></td>
                    </tr>
                    {% endfor %}
                </tbody>
            </table>
            {% else %}
            <p class="meta">No segments uploaded yet.</p>
            {% endif %}
        </div>
    </div>
    {% else %}
    <p>No archives yet.</p>
    {% endfor %}
</body>
</html>
"""

def _load_config():
    config_path = os.environ.get("KICKARR_CONFIG", "config/config.yaml")
    try:
        with open(config_path, "r", encoding="utf-8") as config_file:
            return yaml.safe_load(config_file) or {}
    except (OSError, yaml.YAMLError):
        return {}


def _database_path():
    return _load_config().get("database", {}).get("path", "data/kickarr.db")


@app.route('/')
def index():
    with KickDB(_database_path()) as db:
        vods = []
        for row in db.get_history():
            vod = dict(row)
            vod["archives"] = [dict(archive) for archive in db.get_archives(vod["id"])]
            resolutions = {}
            for archive in vod["archives"]:
                kind = archive.get("kind", "main")
                if kind not in resolutions:
                    resolutions[kind] = {"count": 0, "size_bytes": 0, "message_url": ""}
                resolutions[kind]["count"] += 1
                meta = archive.get("metadata")
                if isinstance(meta, str):
                    meta = json.loads(meta or "{}")
                resolutions[kind]["size_bytes"] += int(meta.get("size_bytes", 0))
                if archive.get("message_url"):
                    resolutions[kind]["message_url"] = archive["message_url"]
            vod["resolutions"] = resolutions
            vods.append(vod)
    return render_template_string(INDEX_TEMPLATE, vods=vods)


@app.route('/vod/<vod_id>')
def detail(vod_id):
    with KickDB(_database_path()) as db:
        row = db.conn.execute("SELECT * FROM vods WHERE id = ?", (vod_id,)).fetchone()
        if not row:
            return "VOD not found", 404
        vod = dict(row)
        vod["archives"] = [dict(a) for a in db.get_archives(vod_id)]

        resolutions = {}
        for archive in vod["archives"]:
            kind = archive.get("kind", "main")
            segments = db.get_archive_segments(vod_id, archive["backend"], kind=kind)
            seg_list = [dict(s) for s in segments]
            total_bytes = 0
            for s in seg_list:
                try:
                    meta = json.loads(s["metadata"] or "{}")
                    total_bytes += int(meta.get("size_bytes", 0))
                except (ValueError, TypeError):
                    pass
            resolutions[kind] = {
                "archive": archive,
                "segments": seg_list,
                "segment_count": len(seg_list),
                "total_bytes": total_bytes,
            }
        vod["resolutions"] = resolutions
    return render_template_string(DETAIL_TEMPLATE, vod=vod)


@app.route('/retry/<vod_id>')
def retry(vod_id):
    with KickDB(_database_path()) as db:
        db.requeue_failed(vod_id)
    return redirect(url_for('detail', vod_id=vod_id))


if __name__ == "__main__":
    web_settings = _load_config().get("web", {})
    app.run(
        host=web_settings.get("host", "127.0.0.1"),
        port=int(web_settings.get("port", 5000)),
        debug=False,
    )
