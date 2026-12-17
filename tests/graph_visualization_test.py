import json
import re
import unittest

from spanner_graphs.graph_visualization import generate_visualization_html

_JS_UNESCAPE_RE = re.compile(r"\\(\\|r|u([0-9a-fA-F]{4}))")
_BOOTSTRAP_START_MARKER = "<script>\n    (() => {\n        // All interpolated values"


def _extract_bootstrap_script(html_content: str) -> str:
    start = html_content.rfind(_BOOTSTRAP_START_MARKER)
    assert start != -1, "Missing bootstrap script element"
    body_start = start + len("<script>")
    end = html_content.find("</script>", body_start)
    assert end != -1, "Missing closing </script> tag for bootstrap script"
    return html_content[body_start:end]


def _extract_template_field(script_content: str, field_name: str) -> str:
    match = re.search(rf"{field_name}:\s*`([^`]*)`", script_content, re.DOTALL)
    assert match is not None, f"Missing template literal field: {field_name}"
    return match.group(1)


def _decode_js_template_literal(raw: str) -> str:
    def _replace(match: re.Match) -> str:
        token = match.group(1)
        if token == "\\":
            return "\\"
        if token == "r":
            return "\r"
        return chr(int(match.group(2), 16))

    return _JS_UNESCAPE_RE.sub(_replace, raw)


class TestGraphVisualizationHtml(unittest.TestCase):
    def test_renders_escaped_template_literals_compatible_with_downstream_extractors(self):
        params = json.dumps({"widget_id": "abc-123"})
        html = generate_visualization_html(
            query="GRAPH FinGraph MATCH (n) RETURN n",
            port=8195,
            params=params,
            token="secret-token",
        )

        # Compatibility check for downstream callers that extract widget_id via regex.
        params_match = re.search(r"params:\s*`([^`]*)`", html)
        self.assertIsNotNone(params_match)
        self.assertEqual(json.loads(params_match.group(1)), {"widget_id": "abc-123"})

        script = _extract_bootstrap_script(html)
        cell_id = _extract_template_field(script, "id")
        self.assertEqual(_extract_template_field(script, "port"), "8195")
        self.assertEqual(_extract_template_field(script, "params"), params)
        self.assertEqual(
            _extract_template_field(script, "query"),
            "GRAPH FinGraph MATCH (n) RETURN n",
        )
        self.assertEqual(_extract_template_field(script, "token"), "secret-token")
        self.assertIn(f'class="mount-{cell_id}"', html)

    def test_escapes_xss_payloads_in_params_query_port_and_token(self):
        payloads = [
            "`,hacked:alert(1),foo:`",
            "\\`,hacked:alert(1),foo:`",
            "${alert(1)}",
            "\\${alert(1)}",
            "</script><script>alert(1)</script>",
            "</SCRIPT >",
            "<!-- <script>alert(1)</script> -->",
            "trailing\\\\",
            "single-trailing\\",
            r"literal-escape\u0060",
            'line1\r\nline2\u2028line3\u2029"quotes"',
        ]
        for payload in payloads:
            with self.subTest(payload=payload):
                params = json.dumps({"payload": payload})
                query = f"GRAPH `MyGraph` /* {payload} */ MATCH (n) RETURN n"
                html = generate_visualization_html(
                    query=query,
                    port=payload,
                    params=params,
                    token=payload,
                )

                script = _extract_bootstrap_script(html)
                self.assertNotIn("</script>", script.lower())
                trailing_html = html[html.rfind(_BOOTSTRAP_START_MARKER) :]
                self.assertEqual(trailing_html.lower().count("</script>"), 1)

                expected_fields = {
                    "params": params,
                    "query": query,
                    "token": payload,
                    "port": payload,
                }
                for field_name, expected in expected_fields.items():
                    raw_field = _extract_template_field(script, field_name)
                    for forbidden in ("`", "$", "<", ">", "\r", "\u2028", "\u2029"):
                        self.assertNotIn(
                            forbidden,
                            raw_field,
                            f"Unescaped {forbidden!r} found in {field_name}",
                        )
                    self.assertEqual(_decode_js_template_literal(raw_field), expected)

                decoded_params = _decode_js_template_literal(
                    _extract_template_field(script, "params")
                )
                self.assertEqual(json.loads(decoded_params)["payload"], payload)

    def test_normalizes_legacy_escaped_params(self):
        params_dict = {
            "args": {"project": "p", "location": "US", "bigquery_api_endpoint": None},
            "label": "`,hacked:alert(1),${1+1},</script><script>alert(1)</script>\"quote\"\\slash\nnewline",
        }
        raw_params = json.dumps(params_dict)
        legacy_escaped = raw_params.replace("\\", "\\\\").replace('"', '\\"')

        html = generate_visualization_html(
            query="placeholder query",
            port=0,
            params=legacy_escaped,
        )

        script = _extract_bootstrap_script(html)
        raw_field = _extract_template_field(script, "params")
        for forbidden in ("`", "$", "<", ">"):
            self.assertNotIn(forbidden, raw_field)
        self.assertNotIn("</script>", raw_field.lower())

        decoded_params = _decode_js_template_literal(raw_field)
        self.assertEqual(decoded_params, raw_params)
        self.assertEqual(json.loads(decoded_params), params_dict)

    def test_port_and_none_values(self):
        for port, expected in [(0, "0"), (8195, "8195"), (None, "")]:
            with self.subTest(port=port):
                html = generate_visualization_html(
                    query="SELECT 1", port=port, params="{}"
                )
                script = _extract_bootstrap_script(html)
                self.assertEqual(_extract_template_field(script, "port"), expected)

        html_none = generate_visualization_html(
            query=None, port=None, params=None, token=None
        )
        script_none = _extract_bootstrap_script(html_none)
        for field_name in ("query", "port", "params", "token"):
            self.assertEqual(_extract_template_field(script_none, field_name), "")


if __name__ == "__main__":
    unittest.main()
