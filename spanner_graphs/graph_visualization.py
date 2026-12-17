# Copyright 2025 Google LLC

# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at

#     https://www.apache.org/licenses/LICENSE-2.0

# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Magic class for our visualization"""

import base64
import json
import os
import re
from typing import Any
import uuid

from jinja2 import Template

_LEGACY_TEMPLATE_ESCAPE_RE = re.compile(r'\\([\\"])')


def _normalize_legacy_escaped_params(params: str) -> str:
    """Normalizes params strings pre-escaped for legacy backtick literals.

    Older callers (such as bigquery-magics) pre-escape backslashes and double
    quotes in a JSON string before passing it to generate_visualization_html.
    If params is not already valid JSON and unescaping those legacy sequences
    produces valid JSON, return the unescaped JSON string.
    """
    if not isinstance(params, str) or not params:
        return params

    try:
        json.loads(params)
        return params
    except (json.JSONDecodeError, TypeError):
        pass

    stripped = _LEGACY_TEMPLATE_ESCAPE_RE.sub("", params)
    if "\\" in stripped or '"' in stripped:
        return params

    unescaped = _LEGACY_TEMPLATE_ESCAPE_RE.sub(r"\1", params)
    try:
        json.loads(unescaped)
        return unescaped
    except (json.JSONDecodeError, TypeError):
        return params


def _escape_js_template_literal(value: Any) -> str:
    """Escapes a value for safe interpolation inside a JS template literal in <script>.

    Escapes backslashes, template-literal delimiters/substitutions (backtick and `$`),
    HTML script-breakout characters (`<` and `>`), and JS line terminators (`\r`,
    U+2028, U+2029) using standard JS character/Unicode escapes.
    """
    if value is None:
        return ""
    text = str(value)
    return (
        text.replace("\\", "\\\\")
        .replace("`", "\\u0060")
        .replace("$", "\\u0024")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("\r", "\\r")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )

def _load_file(path: list[str]) -> str:
        file_path = os.path.sep.join(path)
        if not os.path.exists(file_path):
                raise FileNotFoundError(f"Template file not found: {file_path}")

        with open(file_path, 'r') as file:
                content = file.read()

        return content

def _load_image(path: list[str]) -> str:
    file_path = os.path.sep.join(path)
    if not os.path.exists(file_path):
        print("image does not exist")
        return ''

    if file_path.lower().endswith('.svg'):
        with open(file_path, 'r') as file:
            svg = file.read()
            return base64.b64encode(svg.encode('utf-8')).decode('utf-8')
    else:
        with open(file_path, 'rb') as file:
            return base64.b64decode(file.read()).decode('utf-8')

def generate_visualization_html(query: str, port: int, params: str, token: str = ""):
        # Get the directory of the current file (magics.py)
        current_dir = os.path.dirname(os.path.abspath(__file__))

        # Go up directories until we find the 'templates' folder
        search_dir = current_dir
        while 'frontend' not in os.listdir(search_dir):
            parent = os.path.dirname(search_dir)
            if parent == search_dir:  # We've reached the root directory after I updated
                raise FileNotFoundError("Could not find 'frontend' directory")
            search_dir = parent

        template_content = _load_file([search_dir, 'frontend', 'static', 'jupyter.html'])

        # Load the JavaScript bundle directly
        js_file_path = os.path.join(search_dir, 'third_party', 'index.js')
        try:
            with open(js_file_path, 'r', encoding='utf-8') as js_file:
                bundled_js_code = f'<script>{js_file.read()}</script>'
        except FileNotFoundError:
            # If the bundle doesn't exist, provide a helpful error message
            bundled_js_code = '<script>console.error("JavaScript bundle not found. Please run `cd frontend && npm run build` to generate it.");</script>'

        # Retrieve image content
        graph_background_image = _load_image([search_dir, "frontend", "static", "graph-bg.svg"])

        # Create a Jinja2 template
        template = Template(template_content)

        cell_id = uuid.uuid4().hex  # Prevent html/js selector collisions between cells
        normalized_params = _normalize_legacy_escaped_params(params)

        # Render the template with the graph data and JavaScript content
        html_content = template.render(
            graph_background_image=graph_background_image,
            bundled_js_code=bundled_js_code,  # Pass the actual JS code instead of the path
            query=_escape_js_template_literal(query),
            params=_escape_js_template_literal(normalized_params),
            port=_escape_js_template_literal("" if port is None else str(port)),
            token=_escape_js_template_literal(token),
            id=cell_id,
        )

        return html_content
