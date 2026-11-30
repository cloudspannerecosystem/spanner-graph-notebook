# Copyright 2024 Google LLC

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

import argparse
import base64
import random
import uuid
from enum import Enum, auto
import json
import os
import sys
from threading import Thread
import re
from dataclasses import is_dataclass, asdict

from IPython.core.display import HTML, JSON
from IPython.core.magic import Magics, magics_class, cell_magic
from IPython.display import display, clear_output
from networkx import DiGraph
import ipywidgets as widgets
from ipywidgets import interact
from jinja2 import Template

from spanner_graphs.database import DatabaseSelector
from spanner_graphs.exec_env import get_database_instance
from spanner_graphs.graph_server import (
    GraphServer, execute_query, execute_node_expansion,
    validate_node_expansion_request
)
from spanner_graphs.graph_visualization import generate_visualization_html

singleton_server_thread: Thread = None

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

def _parse_element_display(element_rep: str) -> dict[str, str]:
    """Helper function to parse element display fields into a dict."""
    if not element_rep:
        return {}
    res = {
        e.strip().split(":")[0].lower(): e.strip().split(":")[1]
        for e in element_rep.strip().split(",")
    }
    return res

def is_colab() -> bool:
    """Check if code is running in Google Colab"""
    try:
        import google.colab
        return True
    except ImportError:
        return False

def receive_query_request(query: str, params: str):
    try:
        params_dict = json.loads(params)
        session = GraphServer.get_session(params_dict.get("session_id"))
        if not session:
            return JSON({"error": "Invalid or missing session in params"})
        return JSON(execute_query(selector_dict=session.selector, query=session.query))
    except Exception as e:
        return JSON({"error": str(e)})

def receive_node_expansion_request(request: dict, params_str: str):
    """Handle node expansion requests in Google Colab environment

    Args:
        request: A dictionary containing node expansion details including:
            - uid: str - Unique identifier of the node to expand
            - node_labels: List[str] - Labels of the node
            - node_properties: List[Dict] - Properties of the node with key, value, and type
            - direction: str - Direction of expansion ("INCOMING" or "OUTGOING")
            - edge_label: Optional[str] - Label of edges to filter by
        params_str: A JSON string containing connection parameters:
            - session_id: str - Kernel-registered session identifier

    Returns:
        JSON: A JSON-serialized response containing either:
            - The query results with nodes and edges
            - An error message if the request failed
    """
    try:
        params_dict = json.loads(params_str)
        session = GraphServer.get_session(params_dict.get("session_id"))
        if not session:
            return JSON({"error": "Invalid or missing session in params"})

        return JSON(execute_node_expansion(selector_dict=session.selector, graph=session.graph, request=request))
    except BaseException as e:
        return JSON({"error": str(e)})

def custom_json_serializer(o):
    """A JSON serializer that handles dataclasses and enums."""
    if is_dataclass(o):
        return asdict(o)
    if isinstance(o, Enum):
        return f"{o.__class__.__name__}.{o.name}"
    raise TypeError(f"Object of type {o.__class__.__name__} is not JSON serializable")

@magics_class
class NetworkVisualizationMagics(Magics):
    """Network visualizer with Networkx"""

    def __init__(self, shell):
        super().__init__(shell)
        self.database = None
        self.limit = 5
        self.args = None
        self.cell = None
        self.selector = None

        if is_colab():
            from google.colab import output
            output.register_callback('graph_visualization.Query', receive_query_request)
            output.register_callback('graph_visualization.NodeExpansion', receive_node_expansion_request)
        else:
            global singleton_server_thread
            alive = singleton_server_thread and singleton_server_thread.is_alive()
            if not alive:
                singleton_server_thread = GraphServer.init()

    def visualize(self):
        """Helper function to create and display the visualization"""
        # Extract the graph name from the query (if present)
        graph = ""
        if 'GRAPH ' in self.cell.upper():
            match = re.search(r'GRAPH\s+(\w+)', self.cell, re.IGNORECASE)
            if match:
                graph = match.group(1)

        # Register the selector, graph, and query on the kernel side so the
        # browser only passes an opaque session_id.
        session_id = GraphServer.register_session(
            selector=self.selector,
            graph=graph,
            query=self.cell,
        )
        params = {"session_id": session_id}

        # Generate the HTML content
        html_content = generate_visualization_html(
            query="",
            port=GraphServer.port,
            params=json.dumps(params),
            token="" if is_colab() else GraphServer.auth_token,
        )

        display(HTML(html_content))

    @cell_magic
    def spanner_graph(self, line: str, cell: str):
        """spanner_graph function"""

        parser = argparse.ArgumentParser(
            description="Visualize network from Spanner database",
            exit_on_error=False)
        parser.add_argument("--project", help="GCP project ID")
        parser.add_argument("--instance",
                            help="Spanner instance ID")
        parser.add_argument("--database",
                            help="Spanner database ID")
        parser.add_argument("--mock",
                            action="store_true",
                            help="Use mock database")
        parser.add_argument("--infra_db_path",
                            action="store_true",
                            help="Connect to internal Infra Spanner")
        parser.add_argument(
            "--endpoint",
            type=str,
            required=False,
            help="Spanner endpoint (e.g. host:port)",
        )
        parser.add_argument(
            "--instance_type",
            type=str,
            required=False,
            help="Spanner instance type (e.g. omni)",
        )
        parser.add_argument(
            "--experimental_host",
            type=str,
            required=False,
            help="[Deprecated: Use --endpoint instead] Spanner experimental host endpoint",
        )
        parser.add_argument(
            "--use_plain_text",
            action="store_true",
            help="[Spanner Omni] Use plain text communication",
        )
        parser.add_argument(
            "--ca_certificate",
            type=str,
            required=False,
            help="[Spanner Omni] CA certificate path",
        )
        parser.add_argument(
            "--client_certificate",
            type=str,
            required=False,
            help="[Spanner Omni] Client certificate path",
        )
        parser.add_argument(
            "--client_key",
            type=str,
            required=False,
            help="[Spanner Omni] Client key path",
        )

        try:
            args = parser.parse_args(line.split())
            selector = None
            if args.experimental_host:
                import warnings
                warnings.warn(
                    "--experimental_host is deprecated, please use --instance_type omni --endpoint instead.",
                    DeprecationWarning,
                    stacklevel=2,
                )
                if not args.endpoint:
                    args.endpoint = args.experimental_host
                if not args.instance_type:
                    args.instance_type = "omni"

            is_omni = args.instance_type is not None and args.instance_type.strip().lower() == "omni"
            if not is_omni:
                if args.use_plain_text or args.ca_certificate or args.client_certificate or args.client_key:
                    raise ValueError("use_plain_text, ca_certificate, client_certificate and client_key are only supported for Spanner Omni")
            if args.mock:
                selector = DatabaseSelector.mock()
            elif args.infra_db_path:
                selector = DatabaseSelector.infra(infra_db_path=args.database)
            elif is_omni:
                if not args.endpoint:
                    raise ValueError("endpoint is required for Spanner Omni")
                if not args.database:
                    raise ValueError("database is required for Spanner Omni")
                if args.use_plain_text:
                    if args.ca_certificate or args.client_certificate or args.client_key:
                        raise ValueError("When use_plain_text is true, no other certificate parameters should be set.")
                elif not args.ca_certificate:
                    raise ValueError("Either use_plain_text must be true or ca_certificate must be set.")

                if bool(args.client_certificate) != bool(args.client_key):
                    raise ValueError("client_certificate and client_key must both be provided together.")

                selector = DatabaseSelector.omni(
                    endpoint=args.endpoint,
                    database=args.database,
                    use_plain_text=args.use_plain_text,
                    ca_certificate=args.ca_certificate,
                    client_certificate=args.client_certificate,
                    client_key=args.client_key,
                    instance_type=args.instance_type or "omni",
                    project=args.project,
                    instance=args.instance,
                )
            else:
                if not (args.project and args.instance):
                    raise ValueError(
                        "Please provide `--project` and `--instance` for Cloud Spanner."
                    )
                selector = DatabaseSelector.cloud(args.project, args.instance, args.database, endpoint=args.endpoint)

            if not args.mock and (not cell or not cell.strip()):
                print("Error: Query is required.")
                return

            self.args = args
            self.cell = cell
            self.selector = selector
            self.database = get_database_instance(self.selector)
            clear_output(wait=True)
            self.visualize()
        except BaseException as e:
            print(f"Error: {e}")
            print("       %%spanner_graph --project <proj> --instance <inst> --database <db>")
            print("       %%spanner_graph --mock")
            print("       %%spanner_graph --instance_type omni --endpoint <endpoint> --database <db> [--use_plain_text] [--ca_certificate <path>] [--client_certificate <path>] [--client_key <path>]")
            print("       Graph query here...")

def load_ipython_extension(ipython):
    """Registration function"""
    ipython.register_magics(NetworkVisualizationMagics)
