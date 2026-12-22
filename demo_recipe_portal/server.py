"""
demo_recipe_portal/server.py - Local Drift Lab Web Portal (127.0.0.1 only)

Multi-step portal:
  Dashboard -> Records -> Filter -> Export CSV -> Confirmation

Drift toggles (query params):
  - drift_popup=1  : injects an announcement modal obscuring the Export button
  - drift_rename=1 : renames Export button from #btn-export ("Export Report")
                     to #btn-download-v2 ("Download CSV")

Clicking the export button triggers a POST /api/export request that writes
a real CSV report strictly into the configured isolated output directory.
"""

from __future__ import annotations

import http.server
import json
import socketserver
import threading
import urllib.parse
from pathlib import Path
from typing import Optional


def _build_portal_html(drift_popup: bool, drift_rename: bool) -> str:
    export_id = "btn-download-v2" if drift_rename else "btn-export"
    export_label = "Download CSV" if drift_rename else "Export Report"
    popup_html = ""
    if drift_popup:
        popup_html = """
        <div id="drift-modal-overlay" role="dialog" aria-label="Announcement"
             style="position:fixed;inset:0;background:rgba(0,0,0,0.65);display:flex;align-items:center;justify-content:center;z-index:9999;">
          <div style="background:#1f1f23;border:1px solid #3f3f46;border-radius:10px;padding:24px;max-width:380px;color:#ececef;">
            <h3 style="margin:0 0 8px 0;">Portal Notice</h3>
            <p style="margin:0 0 16px 0;color:#9898a3;font-size:13px;">Scheduled maintenance window this weekend.</p>
            <button id="btn-dismiss-popup" type="button"
                    onclick="document.getElementById('drift-modal-overlay').remove()"
                    style="background:#e4e4e7;color:#141416;border:none;border-radius:6px;padding:8px 14px;cursor:pointer;font-weight:600;">
              Dismiss
            </button>
          </div>
        </div>
        """

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <title>MAC Drift Lab Portal</title>
  <style>
    body {{ font-family: system-ui, sans-serif; background:#141416; color:#ececef; margin:0; padding:24px; }}
    nav a, button {{ background:#1f1f23; color:#ececef; border:1px solid #2a2a2f; border-radius:6px; padding:8px 14px; cursor:pointer; text-decoration:none; margin-right:8px; }}
    button.primary {{ background:#e4e4e7; color:#141416; border-color:#e4e4e7; font-weight:600; }}
    .card {{ background:#19191c; border:1px solid #2a2a2f; border-radius:10px; padding:18px; margin-top:16px; max-width:680px; }}
    table {{ min-width:480px; border-collapse:collapse; margin-top:10px; font-size:13px; }}
    th, td {{ border-bottom:1px solid #2a2a2f; padding:8px; text-align:left; }}
  </style>
</head>
<body>
  <header>
    <h2>Dashboard</h2>
    <nav>
      <button id="nav-records" type="button" onclick="showRecords()">Records</button>
    </nav>
  </header>

  <section id="records-section" class="card" style="display:none;">
    <h3>Records Table</h3>
    <div id="filter-pending" style="color:#9898a3;font-size:12px;margin-bottom:8px;">Filter not applied</div>
    <button id="btn-filter" type="button" onclick="applyFilter()">Apply Filter</button>
    <button id="{export_id}" class="primary" type="button" onclick="exportCsv()">{export_label}</button>
    <table>
      <thead><tr><th>ID</th><th>Category</th><th>Amount</th></tr></thead>
      <tbody>
        <tr><td>101</td><td>Water Supply</td><td>4500.00</td></tr>
        <tr><td>102</td><td>Street Lights</td><td>3200.00</td></tr>
      </tbody>
    </table>
  </section>

  <section id="confirm-section" class="card" style="display:none;">
    <h3 id="confirm-status">Export Complete</h3>
    <p id="confirm-detail" style="color:#9898a3;font-size:13px;"></p>
  </section>

  {popup_html}

  <script>
    function showRecords() {{
      document.getElementById('records-section').style.display = 'block';
    }}
    function applyFilter() {{
      const el = document.getElementById('filter-pending');
      if (el) el.remove();
    }}
    async function exportCsv() {{
      const res = await fetch('/api/export', {{ method: 'POST' }});
      const data = await res.json();
      if (data.ok) {{
        document.getElementById('confirm-section').style.display = 'block';
        document.getElementById('confirm-detail').textContent = 'Saved: ' + data.path + ' (' + data.size + ' bytes)';
      }}
    }}
  </script>
</body>
</html>
"""


class DriftLabServer:
    """Thread-backed local HTTP server strictly bound to 127.0.0.1."""

    def __init__(self, output_dir: Path, port: int = 0):
        self.output_dir = Path(output_dir)
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.port = port
        self._httpd: Optional[socketserver.TCPServer] = None
        self._thread: Optional[threading.Thread] = None

    @property
    def base_url(self) -> str:
        if not self._httpd:
            raise RuntimeError("Server not started")
        host, p = self._httpd.server_address[:2]
        return f"http://{host}:{p}"

    def start(self) -> str:
        output_dir = self.output_dir

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format, *args):  # noqa: A002
                return

            def do_GET(self):  # noqa: N802
                parsed = urllib.parse.urlparse(self.path)
                qs = urllib.parse.parse_qs(parsed.query)
                drift_popup = qs.get("drift_popup", ["0"])[0] == "1"
                drift_rename = qs.get("drift_rename", ["0"])[0] == "1"
                body = _build_portal_html(drift_popup, drift_rename).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):  # noqa: N802
                if self.path.startswith("/api/export"):
                    out_file = output_dir / "portal_export.csv"
                    csv_content = "id,category,amount\n101,Water Supply,4500.00\n102,Street Lights,3200.00\n"
                    out_file.write_text(csv_content, encoding="utf-8")
                    payload = json.dumps({
                        "ok": True,
                        "path": str(out_file),
                        "size": out_file.stat().st_size,
                    }).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                else:
                    self.send_response(404)
                    self.end_headers()

        class ReusableTCP(socketserver.TCPServer):
            allow_reuse_address = True

        self._httpd = ReusableTCP(("127.0.0.1", self.port), Handler)
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()
        return self.base_url

    def stop(self) -> None:
        if self._httpd:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None
        if self._thread:
            self._thread.join(timeout=2)
            self._thread = None
