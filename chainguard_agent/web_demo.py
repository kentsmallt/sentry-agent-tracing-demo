"""Zero-dependency local Web Demo for ChainGuard SRE + Sentry Agent Tracing.

Run: python -m chainguard_agent web --port 8765
Provides an interactive dashboard to trigger Buggy vs. Fixed runs, inspect the
emitted Sentry 3.x gen_ai.* span waterfall, and stream traces to SENTRY_DSN.
"""

from __future__ import annotations

import json
import os
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any

from .agent import ChainGuardRunner
from .benchmark import run_comparison
from .tracing import CapturedSpan, init_sentry_tracing


HTML_PAGE = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width,initial-scale=1" />
  <title>ChainGuard SRE — Sentry Agent Tracing Demo</title>
  <style>
    :root { --bg:#0d1117; --card:#161b22; --border:#30363d; --fg:#e6edf3; --muted:#8b949e; --purple:#8957e5; --green:#238636; --red:#f85149; --amber:#d29922; }
    body { margin:0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; background:var(--bg); color:var(--fg); }
    .wrap { max-width: 1080px; margin: 0 auto; padding: 28px 20px 60px; }
    h1 { margin: 0 0 8px; font-size: 26px; }
    .sub { color: var(--muted); margin: 0 0 22px; }
    .bar { display:flex; gap:10px; flex-wrap:wrap; margin-bottom: 22px; }
    button { border:1px solid var(--border); background:var(--card); color:var(--fg); padding:10px 16px; border-radius:8px; cursor:pointer; font-weight:600; }
    button.primary { background:var(--purple); border-color:var(--purple); }
    button.danger { border-color:var(--red); color:#ff7b72; }
    button.ok { border-color:var(--green); color:#3fb950; }
    .grid { display:grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); gap:12px; margin-bottom:20px; }
    .card { background:var(--card); border:1px solid var(--border); border-radius:10px; padding:16px; }
    .label { font-size:12px; color:var(--muted); text-transform:uppercase; letter-spacing:.04em; }
    .val { font-size:24px; font-weight:700; margin-top:6px; }
    table { width:100%; border-collapse:collapse; font-size:13px; }
    th, td { text-align:left; padding:8px 10px; border-bottom:1px solid var(--border); }
    .pill { display:inline-block; padding:2px 8px; border-radius:999px; font-size:11px; font-weight:600; }
    .pill.ok { background:rgba(35,134,54,.2); color:#3fb950; }
    .pill.err { background:rgba(248,81,73,.2); color:#ff7b72; }
    .pill.op { background:rgba(137,87,229,.22); color:#d2a8ff; }
    pre { background:#090c10; border:1px solid var(--border); border-radius:8px; padding:12px; overflow:auto; font-size:12px; }
  </style>
</head>
<body>
  <div class="wrap">
    <h1>ChainGuard SRE — Sentry Agent Tracing Demo</h1>
    <p class="sub">Multi-agent RPC incident triage instrumented with Sentry Python SDK 3.1.0 (<code>gen_ai.invoke_agent</code>, <code>gen_ai.chat</code>, <code>gen_ai.execute_tool</code>, Conversations).</p>
    <div class="bar">
      <button class="primary" onclick="runCompare()">Run Before vs. After Comparison</button>
      <button class="danger" onclick="runSingle('buggy')">Run Buggy Baseline</button>
      <button class="ok" onclick="runSingle('fixed')">Run Fixed Agent</button>
      <span id="status" style="align-self:center;color:var(--muted);font-size:13px;">Ready</span>
    </div>
    <div id="output"></div>
  </div>
  <script>
    async function runCompare() {
      document.getElementById('status').textContent = 'Running buggy & fixed agents...';
      const res = await fetch('/api/compare', { method: 'POST' });
      const data = await res.json();
      document.getElementById('status').textContent = 'Done (DSN: ' + (data.dsn_configured ? 'LIVE Sentry' : 'Local InMemorySpanTransport') + ')';
      renderComparison(data);
    }
    async function runSingle(profile) {
      document.getElementById('status').textContent = 'Running ' + profile + '...';
      const res = await fetch('/api/run?profile=' + profile, { method: 'POST' });
      const data = await res.json();
      document.getElementById('status').textContent = 'Done (' + profile + ')';
      renderSingle(data);
    }
    function renderComparison(data) {
      const b = data.buggy, f = data.fixed, d = data.deltas;
      document.getElementById('output').innerHTML =
        '<div class="grid">' +
          '<div class="card"><div class="label">Latency Reduction</div><div class="val" style="color:#3fb950">-' + d.latency_reduction_pct + '%</div><div class="sub">' + b.total_latency_ms + ' ms → ' + f.total_latency_ms + ' ms</div></div>' +
          '<div class="card"><div class="label">Total Token Reduction</div><div class="val" style="color:#3fb950">-' + d.token_reduction_pct + '%</div><div class="sub">' + b.total_tokens.toLocaleString() + ' → ' + f.total_tokens.toLocaleString() + '</div></div>' +
          '<div class="card"><div class="label">Tool Errors Eliminated</div><div class="val" style="color:#3fb950">' + b.tool_errors + ' → ' + f.tool_errors + '</div><div class="sub">InvalidChainAliasError fixed</div></div>' +
          '<div class="card"><div class="label">Cost Reduction</div><div class="val" style="color:#3fb950">-' + d.cost_reduction_pct + '%</div><div class="sub">$' + b.estimated_cost_usd.toFixed(5) + ' → $' + f.estimated_cost_usd.toFixed(5) + '</div></div>' +
        '</div>' +
        '<div class="card" style="margin-bottom:16px"><h3>Buggy Baseline Spans (' + data.buggy_spans.length + ')</h3>' + spanTable(data.buggy_spans) + '</div>' +
        '<div class="card"><h3>Fixed Agent Spans (' + data.fixed_spans.length + ')</h3>' + spanTable(data.fixed_spans) + '</div>';
    }
    function renderSingle(data) {
      const r = data.report;
      document.getElementById('output').innerHTML =
        '<div class="card" style="margin-bottom:16px"><h3>Profile: ' + r.profile + ' | Conversation: <code>' + r.conversation_id + '</code></h3>' +
        '<p><strong>Triage:</strong> ' + r.triage_summary + '</p><p><strong>Verifier:</strong> ' + r.verification_summary + '</p></div>' +
        '<div class="card"><h3>Captured Sentry gen_ai.* Spans (' + data.spans.length + ')</h3>' + spanTable(data.spans) + '</div>';
    }
    function spanTable(spans) {
      let rows = spans.map(s => '<tr><td><span class="pill op">' + s.op + '</span></td><td>' + s.name + '</td><td>' + s.duration_ms + ' ms</td><td><span class="pill ' + (s.status === 'error' ? 'err' : 'ok') + '">' + s.status + '</span></td><td>' + (s.tokens || '-') + '</td></tr>').join('');
      return '<table><thead><tr><th>Op</th><th>Span Name</th><th>Duration</th><th>Status</th><th>Tokens / Error</th></tr></thead><tbody>' + rows + '</tbody></table>';
    }
  </script>
</body>
</html>
"""


def _serialize_spans(spans: list[CapturedSpan]) -> list[dict[str, Any]]:
    ordered = sorted(spans, key=lambda s: s.start_timestamp)
    out = []
    for s in ordered:
        tokens = ""
        if s.op == "gen_ai.chat":
            in_t = s.attributes.get("gen_ai.usage.input_tokens", 0)
            out_t = s.attributes.get("gen_ai.usage.output_tokens", 0)
            cache_t = s.attributes.get("gen_ai.usage.cache_read.input_tokens", 0)
            tokens = f"in={in_t} (cache={cache_t}), out={out_t}"
        elif s.status == "error":
            tokens = str(s.attributes.get("error.type", "error"))
        out.append(
            {
                "span_id": s.span_id,
                "parent_span_id": s.parent_span_id,
                "op": s.op,
                "name": s.name,
                "status": s.status,
                "duration_ms": s.duration_ms,
                "tokens": tokens,
            }
        )
    return out


class DemoHandler(BaseHTTPRequestHandler):
    time_scale: float = 0.25

    def _send_json(self, payload: dict[str, Any], status: int = 200) -> None:
        raw = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:  # noqa: N802
        if self.path == "/health":
            self._send_json({"status": "ok", "dsn_configured": bool(os.getenv("SENTRY_DSN"))})
            return
        body = HTML_PAGE.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:  # noqa: N802
        dsn = os.getenv("SENTRY_DSN", "").strip() or None
        if self.path.startswith("/api/compare"):
            comp = run_comparison(dsn=dsn, time_scale=self.time_scale)
            self._send_json(
                {
                    "dsn_configured": bool(dsn),
                    "buggy": comp.buggy.to_dict(),
                    "fixed": comp.fixed.to_dict(),
                    "deltas": comp.summary_deltas(),
                    "buggy_spans": _serialize_spans(comp.buggy_spans),
                    "fixed_spans": _serialize_spans(comp.fixed_spans),
                }
            )
            return
        if self.path.startswith("/api/run"):
            profile = "buggy" if "profile=buggy" in self.path else "fixed"
            capture = init_sentry_tracing(dsn=dsn, environment=f"demo-{profile}")
            rep = ChainGuardRunner(profile=profile, time_scale=self.time_scale).run_incident()
            self._send_json(
                {
                    "dsn_configured": bool(dsn),
                    "report": rep.to_dict(),
                    "spans": _serialize_spans(capture.spans if capture else []),
                }
            )
            return
        self._send_json({"error": "not_found"}, status=404)

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return None


def serve_web_demo(host: str = "127.0.0.1", port: int = 8765) -> None:
    server = HTTPServer((host, port), DemoHandler)
    print(f"ChainGuard SRE Web Demo listening on http://{host}:{port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
