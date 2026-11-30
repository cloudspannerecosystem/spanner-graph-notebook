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

import unittest
from unittest.mock import patch
import requests
import json
from spanner_graphs.graph_server import GraphServer, _TOKEN_HEADER
from spanner_graphs.database import DatabaseSelector, SpannerEnv

class TestSpannerServer(unittest.TestCase):
    def setUp(self):
        self.server_thread = GraphServer.init()

    def tearDown(self):
        GraphServer.stop_server()  # Stop the server after each test
        self.server_thread.join()  # Wait for the thread to finish

    def _auth_headers(self, extra=None):
        headers = {_TOKEN_HEADER: GraphServer.auth_token}
        if extra:
            headers.update(extra)
        return headers

    def test_binds_loopback_only(self):
        self.assertIsNotNone(GraphServer._server)
        bound_host, _ = GraphServer._server.server_address
        self.assertEqual(bound_host, "127.0.0.1")

    def test_ping(self):
        self.assertTrue(self.server_thread.is_alive())

        response = GraphServer.get_ping()
        self.assertEqual(response, {"message": "pong"})

        request = {"data": "ping"}
        response = GraphServer.post_ping(request)
        self.assertEqual(response, {"your_request": request})

    def test_rejects_unauthenticated_requests(self):
        get_ping = GraphServer.build_route(GraphServer.endpoints["get_ping"])
        post_ping = GraphServer.build_route(GraphServer.endpoints["post_ping"])
        post_query = GraphServer.build_route(GraphServer.endpoints["post_query"])
        post_expand = GraphServer.build_route(GraphServer.endpoints["post_node_expansion"])

        for resp in [
            requests.get(get_ping),
            requests.post(post_ping, json={"data": "ping"}),
            requests.post(post_query, json={"params": "{}", "query": "SELECT 1"}),
            requests.post(
                post_query,
                json={"params": "{}", "query": "SELECT 1"},
                headers={_TOKEN_HEADER: "wrong-token"},
            ),
            requests.post(post_expand, json={"params": "{}", "request": {}}),
        ]:
            self.assertEqual(resp.status_code, 401)
            self.assertNotIn("Access-Control-Allow-Origin", resp.headers)

    def test_cors_policy(self):
        route = GraphServer.build_route(GraphServer.endpoints["post_query"])
        ping_route = GraphServer.build_route(GraphServer.endpoints["get_ping"])

        # Cross-origin preflight from non-loopback or null origin is rejected.
        for bad_origin in ("https://evil.example", "null", "http://localhost.evil.example"):
            resp = requests.options(route, headers={"Origin": bad_origin})
            self.assertEqual(resp.status_code, 403)
            self.assertNotIn("Access-Control-Allow-Origin", resp.headers)

        # Loopback preflight succeeds and echoes the exact origin (never '*').
        resp = requests.options(route, headers={"Origin": "http://localhost:8888"})
        self.assertEqual(resp.status_code, 204)
        self.assertEqual(resp.headers.get("Access-Control-Allow-Origin"), "http://localhost:8888")
        self.assertEqual(resp.headers.get("Vary"), "Origin")
        self.assertIn(_TOKEN_HEADER, resp.headers.get("Access-Control-Allow-Headers", ""))

        # Authenticated request from non-loopback Origin does not receive ACAO.
        resp = requests.get(
            ping_route, headers=self._auth_headers({"Origin": "https://evil.example"})
        )
        self.assertEqual(resp.status_code, 200)
        self.assertNotIn("Access-Control-Allow-Origin", resp.headers)

        # Authenticated request from loopback Origin echoes exact origin.
        resp = requests.get(
            ping_route, headers=self._auth_headers({"Origin": "http://127.0.0.1:8888"})
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.headers.get("Access-Control-Allow-Origin"), "http://127.0.0.1:8888")

    def test_unknown_get_path_returns_404(self):
        route = GraphServer.build_route("/setup.py")
        response = requests.get(route, headers=self._auth_headers())
        self.assertEqual(response.status_code, 404)

    def test_post_query_with_mock(self):
        """Test querying with mock database via kernel-registered session"""
        route = GraphServer.build_route(GraphServer.endpoints["post_query"])
        session_id = GraphServer.register_session(
            selector=DatabaseSelector.mock(),
            graph="TestGraph",
            query="GRAPH TestGraph MATCH (n) RETURN n",
        )

        request_data = {
            "params": json.dumps({"session_id": session_id}),
            "query": "",
        }

        response = requests.post(route, json=request_data, headers=self._auth_headers())

        self.assertEqual(response.status_code, 200)
        self.assertNotEqual(response.headers.get("Access-Control-Allow-Origin"), "*")
        response_data = response.json()

        self.assertIn("response", response_data)
        response_body = response_data["response"]
        self.assertIn("nodes", response_body)
        self.assertIn("edges", response_body)
        self.assertIn("schema", response_body)
        self.assertIn("rows", response_body)
        self.assertIn("query_result", response_body)

        self.assertTrue(len(response_body["nodes"]) > 0, "Should have at least one node")
        self.assertTrue(len(response_body["edges"]) > 0, "Should have at least one edge")

        node = response_body["nodes"][0]
        self.assertIn("identifier", node)
        self.assertIn("labels", node)
        self.assertIn("properties", node)

        edge = response_body["edges"][0]
        self.assertIn("identifier", edge)
        self.assertIn("labels", edge)
        self.assertIn("properties", edge)
        self.assertIn("source_node_identifier", edge)
        self.assertIn("destination_node_identifier", edge)

    def test_post_query_ignores_body_selector_and_query(self):
        route = GraphServer.build_route(GraphServer.endpoints["post_query"])

        # Missing session_id with forged body selector is rejected.
        forged_without_session = {
            "params": json.dumps({
                "selector": {
                    "env": str(SpannerEnv.CLOUD),
                    "project": "victim-proj",
                    "instance": "victim-inst",
                    "database": "victim-db",
                }
            }),
            "query": "SELECT * FROM secrets",
        }
        resp = requests.post(route, json=forged_without_session, headers=self._auth_headers())
        self.assertEqual(resp.status_code, 403)

        # With a valid session_id, forged selector and query in body are ignored.
        registered_selector = DatabaseSelector.mock()
        registered_query = "GRAPH TestGraph MATCH (n) RETURN n"
        session_id = GraphServer.register_session(
            selector=registered_selector,
            graph="TestGraph",
            query=registered_query,
        )
        forged_with_session = {
            "params": json.dumps({
                "session_id": session_id,
                "selector": {
                    "env": str(SpannerEnv.CLOUD),
                    "project": "attacker-proj",
                    "instance": "attacker-inst",
                    "database": "attacker-db",
                },
            }),
            "query": "SELECT * FROM secrets",
        }
        with patch("spanner_graphs.graph_server.execute_query") as mock_exec:
            mock_exec.return_value = {"response": {"nodes": [], "edges": []}}
            resp = requests.post(route, json=forged_with_session, headers=self._auth_headers())
            self.assertEqual(resp.status_code, 200)
            mock_exec.assert_called_once_with(
                selector_dict=registered_selector,
                query=registered_query,
            )

    def test_node_expansion_error_handling(self):
        """Test that errors in node expansion are properly handled and returned."""
        route = GraphServer.build_route(GraphServer.endpoints["post_node_expansion"])
        session_id = GraphServer.register_session(
            selector=DatabaseSelector.cloud("test-project", "test-instance", "test-database"),
            graph="test-graph",
            query="GRAPH test-graph MATCH (n) RETURN n",
        )

        request_data = {
            "params": json.dumps({"session_id": session_id}),
            "request": {
                "uid": "test-uid",
                # Missing required node_labels field
                "direction": "INVALID_DIRECTION"  # Invalid direction
            }
        }

        response = requests.post(route, json=request_data, headers=self._auth_headers())

        self.assertEqual(response.status_code, 200)
        response_data = response.json()

        self.assertIn("error", response_data)
        self.assertIsNotNone(response_data["error"])

    def test_node_expansion_rejects_forged_selector_without_session(self):
        route = GraphServer.build_route(GraphServer.endpoints["post_node_expansion"])
        request_data = {
            "params": json.dumps({
                "selector": {
                    "env": str(SpannerEnv.CLOUD),
                    "project": "attacker-proj",
                    "instance": "attacker-inst",
                    "database": "attacker-db",
                },
                "graph": "test-graph",
            }),
            "request": {
                "uid": "test-uid",
                "node_labels": ["Person"],
                "direction": "OUTGOING",
            },
        }
        response = requests.post(route, json=request_data, headers=self._auth_headers())
        self.assertEqual(response.status_code, 403)

if __name__ == '__main__':
    unittest.main()
