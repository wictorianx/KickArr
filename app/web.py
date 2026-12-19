import os
import yaml
from flask import Flask, render_template_string
from app.models.database import KickDB

app = Flask(__name__)

TEMPLATE = """
<!DOCTYPE html>
<html>
<head>
    <title>KickArr Dashboard</title>
    <meta http-equiv="refresh" content="30">
    <style>
        body { font-family: sans-serif; max-width: 900px; margin: 2rem auto; padding: 0 1rem; background: #f4f4f9; }
        h1 { color: #333; border-bottom: 2px solid #53e07d; padding-bottom: 0.5rem; }
        table { width: 100%; border-collapse: collapse; margin-top: 1rem; background: white; box-shadow: 0 1px 3px rgba(0,0,0,0.1); }
        th, td { text-align: left; padding: 1rem; border-bottom: 1px solid #eee; }
        th { background-color: #f8f9fa; font-weight: 600; color: #555; }
        tr:hover { background-color: #fcfcfc; }
        .status-completed { color: #28a745; font-weight: bold; }
        .status-failed { color: #dc3545; font-weight: bold; }
        .status-downloading, .status-streaming, .status-uploading { color: #fd7e14; font-weight: bold; animation: pulse 1.5s infinite; }
        .status-pending { color: #6c757d; }
        @keyframes pulse { 0% { opacity: 1; } 50% { opacity: 0.6; } 100% { opacity: 1; } }
    </style>
</head>
<body>
    <h1>KickArr Dashboard</h1>
    <table>
        <thead>
            <tr>
                <th>Streamer</th>
                <th>Title</th>
                <th>Status</th>
                <th>Archive</th>
                <th>Attempts</th>
                <th>Added At</th>
            </tr>
        </thead>
        <tbody>
            {% for vod in vods %}
            <tr>
                <td>{{ vod.streamer }}</td>
                <td>{{ vod.title }}</td>
                <td class="status-{{ vod.status }}">{{ vod.status|upper }}</td>
                <td>
                    {% for archive in vod.archives %}
                        {% if archive.message_url %}<a href="{{ archive.message_url }}" target="_blank" rel="noopener">{{ archive.backend }} ({{ archive.kind }})</a>{% else %}{{ archive.backend }} ({{ archive.kind }}){% endif %}
                    {% else %}
                        {% if vod.local_path %}Local copy{% else %}—{% endif %}
                    {% endfor %}
                </td>
                <td>{{ vod.attempts or 0 }}</td>
                <td>{{ vod.created_at }}</td>
            </tr>
            {% endfor %}
        </tbody>
    </table>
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
            vods.append(vod)
    return render_template_string(TEMPLATE, vods=vods)

if __name__ == "__main__":
    web_settings = _load_config().get("web", {})
    app.run(
        host=web_settings.get("host", "127.0.0.1"),
        port=int(web_settings.get("port", 5000)),
        debug=False,
    )
