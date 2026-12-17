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

from collections import OrderedDict
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
import hmac
import http.server
import math
import re
import secrets
import socketserver
import json
import threading
from enum import Enum
from typing import Union, Dict, Any
from urllib.parse import urlsplit

import requests
import portpicker
import atexit

from spanner_graphs.conversion import get_nodes_edges
from spanner_graphs.exec_env import get_database_instance
from spanner_graphs.database import DatabaseSelector, SpannerQueryResult, SpannerEnv

_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
_TOKEN_HEADER = "X-Graph-Server-Token"
_MAX_SESSIONS = 256
_UNQUOTED_GQL_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_INT_LITERAL_RE = re.compile(r"^[+-]?\d+$")
_FLOAT_OR_NUMERIC_LITERAL_RE = re.compile(
    r"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?$"
)


def _escape_gql_chars(value: str, quote_char: str) -> str:
    escaped = (
        value.replace("\\", "\\\\")
        .replace("\r", "\\r")
        .replace("\n", "\\n")
        .replace("\t", "\\t")
        .replace("\0", "\\x00")
    )
    return escaped.replace(quote_char, f"\\{quote_char}")


def _quote_gql_identifier(identifier: str) -> str:
    if not isinstance(identifier, str) or not identifier:
        raise ValueError("GQL identifier must be a non-empty string")
    if _UNQUOTED_GQL_IDENT_RE.fullmatch(identifier):
        return identifier
    return f"`{_escape_gql_chars(identifier, '`')}`"


def _quote_gql_string(value: str, delimiter: str = "'''") -> str:
    if not isinstance(value, str):
        raise ValueError("GQL string value must be a string")
    return f"{delimiter}{_escape_gql_chars(value, delimiter[0])}{delimiter}"


@dataclass(frozen=True)
class SessionConfig:
    selector: DatabaseSelector
    graph: str = ""
    query: str = ""

# Supported types for a property
PROPERTY_TYPE_SET = {
    'BOOL',
    'BYTES',
    'DATE',
    'ENUM',
    'INT64',
    'NUMERIC',
    'FLOAT32',
    'FLOAT64',
    'STRING',
    'TIMESTAMP'
}

class NodePropertyForDataExploration:
    def __init__(self, key: str, value: Union[str, int, float, bool], type_str: str):
        self.key = key
        self.value = value
        self.type_str = type_str


class EdgeDirection(Enum):
    INCOMING = "INCOMING"
    OUTGOING = "OUTGOING"


def dict_to_selector(selector_dict: Dict[str, Any]) -> DatabaseSelector:
    """
    Picks the correct DB selector based on the environment the server is running in.
    """
    try:
        env = SpannerEnv[selector_dict['env'].split('.')[-1]]
        if env == SpannerEnv.CLOUD:
            return DatabaseSelector.cloud(selector_dict['project'], selector_dict['instance'], selector_dict['database'], endpoint=selector_dict.get('endpoint'))
        elif env == SpannerEnv.INFRA:
            return DatabaseSelector.infra(selector_dict['infra_db_path'])
        elif env == SpannerEnv.MOCK:
            return DatabaseSelector.mock()
        elif env == SpannerEnv.OMNI:
            return DatabaseSelector.omni(
                endpoint=selector_dict.get("endpoint"),
                database=selector_dict["database"],
                use_plain_text=selector_dict.get("use_plain_text", False),
                ca_certificate=selector_dict.get("ca_certificate"),
                client_certificate=selector_dict.get("client_certificate"),
                client_key=selector_dict.get("client_key"),
                instance_type=selector_dict.get("instance_type", "omni"),
                project=selector_dict.get("project", "default"),
                instance=selector_dict.get("instance", "default"),
            )
        raise ValueError(f"Invalid env in selector dict: {selector_dict}")
    except Exception as e:
        print (f"Unexpected error when fetching selector: {e}")


def is_valid_property_type(property_type: str) -> bool:
    """
    Validates a property type.

    Args:
        property_type: The property type string from the request

    Returns:
        'True' if the property type is valid and supported

    Raises:
        ValueError: If the property type is invalid
    """
    if not property_type:
        raise ValueError("Property type must be provided")

    # Convert to uppercase for case-insensitive comparison
    property_type = property_type.upper()

    # Check if the type is valid
    if property_type not in PROPERTY_TYPE_SET:
        valid_types = ', '.join(sorted(PROPERTY_TYPE_SET))
        raise ValueError(f"Invalid property type: {property_type}. Allowed types are: {valid_types}")

    return True

def validate_node_expansion_request(data) -> (list[NodePropertyForDataExploration], EdgeDirection):
    if not isinstance(data, dict):
        raise ValueError("Request must be a JSON object")

    required_fields = ["uid", "node_labels", "direction"]
    missing_fields = [field for field in required_fields if data.get(field) is None]

    if missing_fields:
        raise ValueError(f"Missing required fields: {', '.join(missing_fields)}")

    uid = data.get("uid")
    if not isinstance(uid, str) or not uid:
        raise ValueError("uid must be a non-empty string")

    edge_label = data.get("edge_label")
    if edge_label is not None and not isinstance(edge_label, str):
        raise ValueError("edge_label must be a string")

    node_labels = data.get("node_labels")
    node_properties = data.get("node_properties", [])

    # Validate node_labels
    if not isinstance(node_labels, list):
        raise ValueError("node_labels must be an array")

    for label in node_labels:
        if not isinstance(label, str) or not label:
            raise ValueError("Each node label must be a non-empty string")

    # Validate node_properties
    if not isinstance(node_properties, list):
        raise ValueError("node_properties must be an array")

    validated_properties: list[NodePropertyForDataExploration] = []
    for idx, prop in enumerate(node_properties):
        if not isinstance(prop, dict):
            raise ValueError(f"Property at index {idx} must be an object")

        if not all(field in prop for field in ["key", "value", "type"]):
            raise ValueError(f"Property at index {idx} is missing required fields (key, value, type)")

        key = prop["key"]
        if not isinstance(key, str) or not key:
            raise ValueError(f"Property key at index {idx} must be a non-empty string")

        try:
            prop_type_raw = prop["type"]
            if isinstance(prop_type_raw, str):
                # This must be True. If not, an exception would be thrown.
                assert(is_valid_property_type(prop_type_raw))
                prop_type_str = prop_type_raw.upper()

                value = prop["value"]
                canonical_value: Union[str, int, float, bool]
                if prop_type_str == 'INT64':
                    if isinstance(value, bool):
                        raise ValueError(f"Property '{key}' value must be a number for type {prop_type_str}")
                    if isinstance(value, int):
                        canonical_value = str(value)
                    elif isinstance(value, str) and _INT_LITERAL_RE.fullmatch(value):
                        canonical_value = str(int(value))
                    else:
                        raise ValueError(f"Property '{key}' value must be a number for type {prop_type_str}")
                elif prop_type_str == 'NUMERIC':
                    if isinstance(value, bool):
                        raise ValueError(f"Property '{key}' value must be a number for type {prop_type_str}")
                    if isinstance(value, str):
                        if not _FLOAT_OR_NUMERIC_LITERAL_RE.fullmatch(value):
                            raise ValueError(f"Property '{key}' value must be a number for type {prop_type_str}")
                        try:
                            if not Decimal(value).is_finite():
                                raise ValueError(f"Property '{key}' value must be a number for type {prop_type_str}")
                        except InvalidOperation:
                            raise ValueError(f"Property '{key}' value must be a number for type {prop_type_str}")
                        canonical_value = value
                    elif isinstance(value, (int, float, Decimal)):
                        try:
                            if not Decimal(str(value)).is_finite():
                                raise ValueError(f"Property '{key}' value must be a number for type {prop_type_str}")
                        except InvalidOperation:
                            raise ValueError(f"Property '{key}' value must be a number for type {prop_type_str}")
                        canonical_value = str(value)
                    else:
                        raise ValueError(f"Property '{key}' value must be a number for type {prop_type_str}")
                elif prop_type_str in ('FLOAT32', 'FLOAT64'):
                    if isinstance(value, bool):
                        raise ValueError(f"Property '{key}' value must be a valid float for type {prop_type_str}")
                    if isinstance(value, str):
                        if not _FLOAT_OR_NUMERIC_LITERAL_RE.fullmatch(value):
                            raise ValueError(
                                f"Property '{key}' value must be a valid float for type {prop_type_str}")
                        try:
                            parsed_float = float(value)
                        except (ValueError, TypeError):
                            raise ValueError(
                                f"Property '{key}' value must be a valid float for type {prop_type_str}")
                        if not math.isfinite(parsed_float):
                            raise ValueError(
                                f"Property '{key}' value must be a valid float for type {prop_type_str}")
                        canonical_value = value
                    elif isinstance(value, (int, float)):
                        if not math.isfinite(float(value)):
                            raise ValueError(
                                f"Property '{key}' value must be a valid float for type {prop_type_str}")
                        canonical_value = str(value)
                    else:
                        raise ValueError(
                            f"Property '{key}' value must be a valid float for type {prop_type_str}")
                elif prop_type_str == 'BOOL':
                    if isinstance(value, bool):
                        canonical_value = "true" if value else "false"
                    elif isinstance(value, str) and value.lower() in ("true", "false"):
                        canonical_value = value.lower()
                    else:
                        raise ValueError(f"Property '{key}' value must be a boolean for type {prop_type_str}")
                else:
                    if not isinstance(value, (str, int, float, bool)):
                        raise ValueError(f"Property '{key}' value must be a scalar for type {prop_type_str}")
                    canonical_value = str(value)

                validated_properties.append(NodePropertyForDataExploration(
                    key=key,
                    value=canonical_value,
                    type_str=prop_type_str
                ))
            else:
                raise ValueError(f"Property type at index {idx} must be a string")
        except ValueError as e:
            raise ValueError(f"Invalid property type in property at index {idx}: {str(e)}")

    try:
        direction = EdgeDirection(data.get("direction"))
    except ValueError:
        raise ValueError(f"Invalid direction: must be INCOMING or OUTGOING, got \"{data.get('direction')}\"")

    return validated_properties, direction

def execute_node_expansion(
    selector_dict: Union[DatabaseSelector, Dict[str, Any]],
    graph: str,
    request: dict) -> dict:
    """Execute a node expansion query to find connected nodes and edges.

    Args:
        params_str: A JSON string containing connection parameters (project, instance, database, graph, mock).
        request: A dictionary containing node expansion request details (uid, node_labels, node_properties, direction, edge_label).

    Returns:
        dict: A dictionary containing the query response with nodes and edges.
    """
    if not isinstance(graph, str) or not graph.strip():
        raise ValueError("Graph name must be a non-empty string")

    node_properties, direction = validate_node_expansion_request(request)

    uid = request.get("uid")
    node_labels = request.get("node_labels")
    edge_label = request.get("edge_label")

    graph_ident = _quote_gql_identifier(graph)
    uid_literal = _quote_gql_string(uid, '"')
    edge = "e" if not edge_label else f"e:{_quote_gql_identifier(edge_label)}"

    # Build the path pattern based on direction
    path_pattern = (
        f"(n)-[{edge}]->(d)"
        if direction == EdgeDirection.OUTGOING
        else f"(n)<-[{edge}]-(d)"
    )

    node_label_str = ""
    if node_labels and len(node_labels) > 0:
        quoted_labels = [_quote_gql_identifier(label) for label in node_labels]
        node_label_str = f": {' & '.join(quoted_labels)}"

    node_property_strings: list[str] = []
    for node_property in node_properties:
        key_ident = _quote_gql_identifier(node_property.key)
        value_str: str
        if node_property.type_str in ('INT64', 'NUMERIC', 'FLOAT32', 'FLOAT64', 'BOOL'):
            value_str = str(node_property.value)
        else:
            value_str = _quote_gql_string(str(node_property.value), "'''")
        node_property_strings.append(f"n.{key_ident}={value_str}")

    query = f"""
        GRAPH {graph_ident}
        LET uid = {uid_literal}
        MATCH (n{node_label_str})
        WHERE {' and '.join(node_property_strings)} {'and' if node_property_strings else ''} STRING(TO_JSON(n).identifier) = uid
        RETURN n

        NEXT

        MATCH {path_pattern}
        RETURN TO_JSON(e) as e, TO_JSON(d) as d
        """

    return execute_query(selector_dict, query)

def execute_query(
    selector_dict: Union[DatabaseSelector, Dict[str, Any]],
    query: str,
) -> Dict[str, Any]:
    """Executes a query against a database and formats the result.

    Connects to a database, runs the query, and processes the resulting object.
    On success, it formats the data into nodes and edges for graph visualization.
    If the query fails, it returns a detailed error message, optionally
    including the database schema to aid in debugging.

    Returns:
        A dictionary containing either the structured 'response' with nodes,
        edges, and other data, or an 'error' key with a descriptive message.
    """
    try:
        selector = (
            selector_dict
            if isinstance(selector_dict, DatabaseSelector)
            else dict_to_selector(selector_dict)
        )
        if selector is None:
            raise ValueError("Invalid database selector")
        db_instance = get_database_instance(selector)

        result: SpannerQueryResult = db_instance.execute_query(query)

        if len(result.rows) == 0 and result.err:
            error_message = f"Query error: \n{getattr(result.err, 'message', str(result.err))}"
            if result.schema_json:
                # Prepend a helpful message if the schema is available
                error_message = (
                    "We've detected an error in your query. To help you troubleshoot, "
                    "the graph schema's layout is shown above.\n\n" + error_message
                )

            # Consolidate the repetitive error response into a single return
            return {
                "response": {
                    "schema": result.schema_json,
                    "query_result": result.data,
                    "nodes": [],
                    "edges": [],
                    "rows": [],
                },
                "error": error_message,
            }

        # Process a successful query result
        nodes, edges = get_nodes_edges(result.data, result.fields, result.schema_json)

        return {
            "response": {
                "nodes": [node.to_json() for node in nodes],
                "edges": [edge.to_json() for edge in edges],
                "schema": result.schema_json,
                "rows": result.rows,
                "query_result": result.data,
            }
        }
    except Exception as e:
        return {"error": getattr(e, "message", str(e))}


class GraphServer:
    port = portpicker.pick_unused_port()
    host = 'http://127.0.0.1'
    url = f"{host}:{port}"

    endpoints = {
        "get_ping": "/get_ping",
        "post_ping": "/post_ping",
        "post_query": "/post_query",
        "post_node_expansion": '/post_node_expansion',
    }

    _server = None
    _server_ready = threading.Event()
    _server_stopped = threading.Event()
    _sessions_lock = threading.Lock()
    _sessions: "OrderedDict[str, SessionConfig]" = OrderedDict()
    auth_token: str = ""

    @staticmethod
    def build_route(endpoint):
        return f"{GraphServer.url}{endpoint}"

    @staticmethod
    def register_session(
        selector: DatabaseSelector, graph: str = "", query: str = ""
    ) -> str:
        session_id = secrets.token_urlsafe(32)
        with GraphServer._sessions_lock:
            GraphServer._sessions[session_id] = SessionConfig(
                selector=selector, graph=graph, query=query
            )
            while len(GraphServer._sessions) > _MAX_SESSIONS:
                GraphServer._sessions.popitem(last=False)
        return session_id

    @staticmethod
    def get_session(session_id: Any) -> Union[SessionConfig, None]:
        if not isinstance(session_id, str) or not session_id:
            return None
        with GraphServer._sessions_lock:
            return GraphServer._sessions.get(session_id)

    @staticmethod
    def clear_sessions():
        with GraphServer._sessions_lock:
            GraphServer._sessions.clear()

    @staticmethod
    def start_server():
        class ThreadedTCPServer(socketserver.TCPServer):
            # Allow socket reuse to avoid "Address already in use" errors
            allow_reuse_address = True
            # Daemon threads automatically terminate when the main program exits
            daemon_threads = True

        if not GraphServer.auth_token:
            GraphServer.auth_token = secrets.token_urlsafe(32)

        try:
            with ThreadedTCPServer(("127.0.0.1", GraphServer.port), GraphServerHandler) as httpd:
                GraphServer._server = httpd
                GraphServer._server_ready.set()
                print("Spanner Graph Notebook loaded")
                httpd.serve_forever()
        finally:
            GraphServer._server = None
            GraphServer._server_stopped.set()

    @staticmethod
    def init():
        GraphServer.auth_token = secrets.token_urlsafe(32)
        GraphServer._server_ready.clear()
        GraphServer._server_stopped.clear()
        server_thread = threading.Thread(target=GraphServer.start_server, daemon=True)
        server_thread.start()
        GraphServer._server_ready.wait(timeout=10.0)
        return server_thread

    @staticmethod
    def stop_server():
        server = GraphServer._server
        if server:
            server.shutdown()
            GraphServer._server_stopped.wait(timeout=5.0)
            print("Spanner Graph Notebook shutting down...")
        GraphServer.auth_token = ""
        GraphServer.clear_sessions()

    @staticmethod
    def set_port(port):
        """Set a specific port for the server to use"""
        GraphServer.port = port
        GraphServer.url = f"{GraphServer.host}:{GraphServer.port}"

    @staticmethod
    def get_ping():
        route = GraphServer.build_route(GraphServer.endpoints["get_ping"])
        response = requests.get(
            route, headers={_TOKEN_HEADER: GraphServer.auth_token}
        )

        if response.status_code == 200:
            return response.json()
        else:
            print(f"Request failed with status code {response.status_code}")
            return False

    @staticmethod
    def post_ping(data):
        route = GraphServer.build_route(GraphServer.endpoints["post_ping"])
        response = requests.post(
            route, json=data, headers={_TOKEN_HEADER: GraphServer.auth_token}
        )

        if response.status_code == 200:
            return response.json()
        else:
            print(f"Request failed with status code {response.status_code}")
            return False

class GraphServerHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def _get_allowed_origin(self) -> Union[str, None]:
        origin = self.headers.get("Origin")
        if not origin:
            return None
        origin = origin.strip()
        try:
            parsed = urlsplit(origin)
        except ValueError:
            return None
        if (
            parsed.scheme in ("http", "https")
            and parsed.hostname in _LOOPBACK_HOSTS
            and parsed.path == ""
            and parsed.query == ""
            and parsed.fragment == ""
            and parsed.username is None
            and parsed.password is None
        ):
            return origin
        return None

    def _is_authenticated(self) -> bool:
        expected = GraphServer.auth_token
        provided = self.headers.get(_TOKEN_HEADER, "")
        return bool(expected) and hmac.compare_digest(provided, expected)

    def do_json_response(self, data, status: int = 200):
        self.send_response(status)
        allowed_origin = self._get_allowed_origin()
        if allowed_origin:
            self.send_header("Access-Control-Allow-Origin", allowed_origin)
            self.send_header("Vary", "Origin")
        self.send_header("Content-type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(data).encode())

    def do_message_response(self, message):
        self.do_json_response({'message': message})

    def do_data_response(self, data):
        self.do_json_response(data)

    def do_error_response(self, message, status: int = 200):
        if isinstance(message, Exception):
            message = str(message)
        self.do_json_response({'error': message}, status=status)

    def parse_post_data(self):
        content_length = int(self.headers.get("Content-Length", 0))
        post_data = self.rfile.read(content_length).decode("utf-8")
        return json.loads(post_data)

    def _resolve_session(self, data: Dict[str, Any]) -> Union[SessionConfig, None]:
        raw_params = data.get("params")
        if isinstance(raw_params, str):
            params = json.loads(raw_params)
        elif isinstance(raw_params, dict):
            params = raw_params
        else:
            return None
        if not isinstance(params, dict):
            return None
        return GraphServer.get_session(params.get("session_id"))

    def handle_get_ping(self):
        self.do_message_response("pong")

    def handle_post_ping(self):
        data = self.parse_post_data()
        self.do_data_response({"your_request": data})

    def handle_post_query(self):
        try:
            data = self.parse_post_data()
            session = self._resolve_session(data)
            if session is None:
                self.do_error_response("Invalid or missing session", status=403)
                return
            response = execute_query(
                selector_dict=session.selector,
                query=session.query
            )
            self.do_data_response(response)
        except Exception as e:
            self.do_error_response(e, status=400)

    def handle_post_node_expansion(self):
        try:
            data = self.parse_post_data()
            session = self._resolve_session(data)
            if session is None:
                self.do_error_response("Invalid or missing session", status=403)
                return
            request_data = data.get("request")

            self.do_data_response(execute_node_expansion(
                selector_dict=session.selector,
                graph=session.graph,
                request=request_data
            ))
        except Exception as e:
            self.do_error_response(e)
            return

    def do_OPTIONS(self):
        allowed_origin = self._get_allowed_origin()
        if not allowed_origin:
            self.send_response(403)
            self.end_headers()
            return
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", allowed_origin)
        self.send_header("Vary", "Origin")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header(
            "Access-Control-Allow-Headers", f"Content-Type, {_TOKEN_HEADER}"
        )
        self.end_headers()

    def do_GET(self):
        if not self._is_authenticated():
            self.do_error_response("Unauthorized", status=401)
            return
        if self.path == GraphServer.endpoints["get_ping"]:
            self.handle_get_ping()
        else:
            self.do_error_response("Not found", status=404)

    def do_POST(self):
        if not self._is_authenticated():
            self.do_error_response("Unauthorized", status=401)
            return
        if self.path == GraphServer.endpoints["post_ping"]:
            self.handle_post_ping()
        elif self.path == GraphServer.endpoints["post_query"]:
            self.handle_post_query()
        elif self.path == GraphServer.endpoints["post_node_expansion"]:
            self.handle_post_node_expansion()
        else:
            self.do_error_response("Not found", status=404)

atexit.register(GraphServer.stop_server)
