import unittest
from unittest.mock import patch, MagicMock
import json

from spanner_graphs.magics import receive_node_expansion_request
from spanner_graphs.graph_server import EdgeDirection, GraphServer
from spanner_graphs.database import DatabaseSelector, SpannerEnv

class TestNodeExpansion(unittest.TestCase):
    def setUp(self):
        self.sample_request = {
            "uid": "node-123",
            "node_labels": ["Person"],
            "node_properties": [
                {"key": "id", "value": "123", "type": "INT64"}
            ],
            "direction": "OUTGOING",
            "edge_label": "CONNECTS_TO"
        }
        self.selector = DatabaseSelector.cloud("test-project", "test-instance", "test-database")
        self.graph = "test_graph"
        self.session_id = GraphServer.register_session(
            selector=self.selector,
            graph=self.graph,
            query="GRAPH test_graph MATCH (n) RETURN n",
        )
        self.sample_params = json.dumps({"session_id": self.session_id})

    def tearDown(self):
        GraphServer.clear_sessions()

    @patch('spanner_graphs.magics.validate_node_expansion_request')
    @patch('spanner_graphs.magics.execute_node_expansion')
    def test_receive_node_expansion_request(self, mock_execute, mock_validate):
        """Test that the receive_node_expansion_request function correctly processes requests."""
        # Setup mock return values
        mock_validate.return_value = ([], EdgeDirection.OUTGOING)
        mock_execute.return_value = {
            "response": {
                "nodes": [],
                "edges": []
            }
        }

        # Call the function
        result = receive_node_expansion_request(self.sample_request, self.sample_params)

        # Verify execute_node_expansion was called with kernel-registered selector & graph
        mock_execute.assert_called_once_with(
            selector_dict=self.selector,
            graph=self.graph,
            request=self.sample_request
        )

        # Verify the result is wrapped in JSON
        self.assertEqual(result.data, mock_execute.return_value)

    @patch('spanner_graphs.magics.validate_node_expansion_request')
    @patch('spanner_graphs.magics.execute_node_expansion')
    def test_receive_node_expansion_request_without_edge_label(self, mock_execute, mock_validate):
        """Test that the receive_node_expansion_request function correctly handles missing edge_label."""
        # Setup mock return values
        mock_validate.return_value = ([], EdgeDirection.OUTGOING)
        mock_execute.return_value = {
            "response": {
                "nodes": [],
                "edges": []
            }
        }

        # Create request without edge_label
        request = self.sample_request.copy()
        del request["edge_label"]

        # Call the function
        result = receive_node_expansion_request(request, self.sample_params)

        # Verify execute_node_expansion was called with kernel-registered selector & graph
        mock_execute.assert_called_once_with(
            selector_dict=self.selector,
            graph=self.graph,
            request=request
        )

        # Verify the result is wrapped in JSON
        self.assertEqual(result.data, mock_execute.return_value)

    def test_receive_node_expansion_request_missing_session(self):
        """Test that a forged selector without a valid session_id is rejected."""
        forged_params = json.dumps({
            "selector": {
                "env": str(SpannerEnv.CLOUD),
                "project": "attacker-project",
                "instance": "attacker-instance",
                "database": "attacker-database",
            },
            "graph": "test_graph",
        })
        result = receive_node_expansion_request(self.sample_request, forged_params)
        self.assertIn("error", result.data)

    @patch('spanner_graphs.magics.validate_node_expansion_request')
    def test_invalid_property_type(self, mock_validate):
        """Test that invalid property types are correctly caught."""
        # Set up the mock to raise a ValueError when called with invalid data
        mock_validate.side_effect = ValueError("Invalid property type")

        # Create a request with invalid property type
        request = {
            "uid": "node-123",
            "node_labels": ["Person"],
            "node_properties": [
                {"key": "id", "value": "123", "type": "INVALID_TYPE"}
            ],
            "direction": "OUTGOING"
        }

        # Call the function and verify it returns an error response
        result = receive_node_expansion_request(request, self.sample_params)
        self.assertIn("error", result.data)
        self.assertIn("Invalid property type", result.data["error"])

    @patch('spanner_graphs.magics.validate_node_expansion_request')
    def test_invalid_direction(self, mock_validate):
        """Test that invalid directions are correctly caught."""
        # Set up the mock to raise a ValueError when called with invalid data
        mock_validate.side_effect = ValueError("Invalid direction")

        # Create a request with invalid direction
        request = {
            "uid": "node-123",
            "node_labels": ["Person"],
            "node_properties": [
                {"key": "id", "value": "123", "type": "INT64"}
            ],
            "direction": "INVALID_DIRECTION"
        }

        # Call the function and verify it returns an error response
        result = receive_node_expansion_request(request, self.sample_params)
        self.assertIn("error", result.data)
        self.assertIn("Invalid direction", result.data["error"])

if __name__ == '__main__':
    unittest.main()
