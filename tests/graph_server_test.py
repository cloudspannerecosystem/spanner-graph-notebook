import unittest
from unittest.mock import patch, MagicMock
import json

from spanner_graphs.graph_server import (
    is_valid_property_type,
    execute_node_expansion,
    dict_to_selector,
)
from spanner_graphs.database import SpannerEnv, DatabaseSelector

class TestPropertyTypeHandling(unittest.TestCase):
    def test_validate_property_type_valid_types(self):
        """Test that valid property types are correctly validated and converted."""
        test_cases = [
            'INT64',
            'STRING',
            'BOOL',
            'NUMERIC',
            'FLOAT32',
            'FLOAT64',
            'DATE',
            'TIMESTAMP',
            'BYTES',
            'ENUM',
            # Test case insensitivity
            'int64',
            'string',
            'Bool',
        ]

        for input_type in test_cases:
            with self.subTest(input_type=input_type):
                self.assertTrue(is_valid_property_type(input_type))

    def test_validate_property_type_invalid_types(self):
        """Test that invalid property types raise appropriate errors."""
        invalid_types = [
            'ARRAY',
            'STRUCT',
            'JSON',
            'PROTO',
            'INVALID_TYPE',
            '',
            None
        ]

        for invalid_type in invalid_types:
            with self.subTest(invalid_type=invalid_type):
                with self.assertRaises(ValueError) as cm:
                    is_valid_property_type(invalid_type)

                if not invalid_type:
                    self.assertEqual(str(cm.exception), "Property type must be provided")
                else:
                    self.assertIn("Invalid property type", str(cm.exception))
                    self.assertIn("Allowed types are:", str(cm.exception))

    @patch('spanner_graphs.graph_server.execute_query')
    def test_property_value_formatting(self, mock_execute_query):
        """Test that property values are correctly formatted based on their type."""
        mock_execute_query.return_value = {"response": {"nodes": [], "edges": []}}

        test_cases = [
            # Numeric types (unquoted)
            ("INT64", "123", "123"),
            ("NUMERIC", "123", "123"),
            ("FLOAT32", "123.45", "123.45"),
            ("FLOAT64", "123.45", "123.45"),
            # Boolean (unquoted)
            ("BOOL", "true", "true"),
            # String types (quoted)
            ("STRING", "hello", "'''hello'''"),
            ("DATE", "2024-03-14", "'''2024-03-14'''"),
            ("TIMESTAMP", "2024-03-14T12:00:00Z", "'''2024-03-14T12:00:00Z'''"),
            ("BYTES", "base64data", "'''base64data'''"),
            ("ENUM", "ENUM_VALUE", "'''ENUM_VALUE'''"),
        ]

        selector_dict = {
            "env": str(SpannerEnv.CLOUD),
            "project": "test-project",
            "instance": "test-instance",
            "database": "test-database",
            "infra_db_path": None
        }
        graph = "test-graph"

        for type_str, value, expected_format in test_cases:
            with self.subTest(type=type_str, value=value):
                # Create a property dictionary
                prop_dict = {"key": "test_property", "value": value, "type": type_str}

                request = {
                    "uid": "test-uid",
                    "node_labels": ["Person"],
                    "node_properties": [prop_dict],
                    "direction": "OUTGOING"
                }

                execute_node_expansion(
                    selector_dict=selector_dict,
                    graph=graph,
                    request=request
                )

                # Extract the actual formatted value from the query
                last_call = mock_execute_query.call_args[0]  # Get the positional args
                query = last_call[1]  # The query is the 2nd positional arg

                # Find the WHERE clause in the query and extract the value
                where_line = [line for line in query.split('\n') if 'WHERE' in line][0]
                expected_pattern = f"n.test_property={expected_format}"
                self.assertIn(expected_pattern, where_line,
                    f"Expected property value pattern {expected_pattern} not found in WHERE clause for type {type_str}")

    @patch('spanner_graphs.graph_server.execute_query')
    def test_property_value_formatting_no_type(self, mock_execute_query):
        """Test that property values are quoted when no type is provided."""
        mock_execute_query.return_value = {"response": {"nodes": [], "edges": []}}

        # Create a property dictionary with string type (since null type is not allowed)
        prop_dict = {"key": "test_property", "value": "test_value", "type": "STRING"}

        selector_dict = {
            "env": str(SpannerEnv.CLOUD),
            "project": "test-project",
            "instance": "test-instance",
            "database": "test-database",
            "infra_db_path": None
        }
        graph = "test-graph"

        request = {
            "uid": "test-uid",
            "node_labels": ["Person"],
            "node_properties": [prop_dict],
            "direction": "OUTGOING"
        }

        execute_node_expansion(
            selector_dict=selector_dict,
            graph=graph,
            request=request
        )

        # Extract the actual formatted value from the query
        last_call = mock_execute_query.call_args[0]  # Get the positional args
        query = last_call[1]  # The query is the 2nd positional arg
        where_line = [line for line in query.split('\n') if 'WHERE' in line][0]
        expected_pattern = "n.test_property='''test_value'''"
        self.assertIn(expected_pattern, where_line,
            "Property value should be quoted when string type is provided")

    @patch('spanner_graphs.graph_server.execute_query')
    def test_node_expansion_escapes_malicious_inputs(self, mock_execute_query):
        """Test that GQL identifiers and string literals are escaped against injection."""
        mock_execute_query.return_value = {"response": {"nodes": [], "edges": []}}
        selector_dict = {
            "env": str(SpannerEnv.MOCK),
        }

        request = {
            "uid": 'uid" OR TRUE -- \\end',
            "node_labels": ["Person` ) RETURN n //", "Valid_Label"],
            "edge_label": "KNOWS`]-(d) RETURN 1 //",
            "node_properties": [
                {"key": "name` = 1 OR 1=1 --", "value": "''' OR TRUE --\\", "type": "STRING"},
                {"key": "escaped_triple", "value": "a\\'''b", "type": "STRING"},
                {"key": "age", "value": "42", "type": "int64"},
                {"key": "score", "value": "-1.5e2", "type": "float64"},
                {"key": "balance", "value": "99.95", "type": "numeric"},
                {"key": "active", "value": True, "type": "bool"},
            ],
            "direction": "OUTGOING",
        }

        execute_node_expansion(
            selector_dict=selector_dict,
            graph="FinGraph` MATCH (x) //",
            request=request,
        )

        query = mock_execute_query.call_args[0][1]
        self.assertIn("GRAPH `FinGraph\\` MATCH (x) //`", query)
        self.assertIn('LET uid = "uid\\" OR TRUE -- \\\\end"', query)
        self.assertIn("MATCH (n: `Person\\` ) RETURN n //` & Valid_Label)", query)
        self.assertIn("MATCH (n)-[e:`KNOWS\\`]-(d) RETURN 1 //`]->(d)", query)
        self.assertIn("n.`name\\` = 1 OR 1=1 --`='''\\'\\'\\' OR TRUE --\\\\'''", query)
        self.assertIn("n.escaped_triple='''a\\\\\\'\\'\\'b'''", query)
        self.assertIn("n.age=42", query)
        self.assertIn("n.score=-1.5e2", query)
        self.assertIn("n.balance=99.95", query)
        self.assertIn("n.active=true", query)

    def test_node_expansion_rejects_invalid_numeric_and_structural_inputs(self):
        """Test strict validation for numeric, boolean, and identifier fields."""
        selector_dict = {"env": str(SpannerEnv.MOCK)}
        invalid_requests = [
            {
                "uid": 123,
                "node_labels": ["Person"],
                "node_properties": [],
                "direction": "OUTGOING",
            },
            {
                "uid": "u1",
                "node_labels": ["Person"],
                "edge_label": 123,
                "node_properties": [],
                "direction": "OUTGOING",
            },
            {
                "uid": "u1",
                "node_labels": ["Person"],
                "node_properties": [{"key": "", "value": "1", "type": "INT64"}],
                "direction": "OUTGOING",
            },
            {
                "uid": "u1",
                "node_labels": ["Person"],
                "node_properties": [{"key": "count", "value": True, "type": "INT64"}],
                "direction": "OUTGOING",
            },
            {
                "uid": "u1",
                "node_labels": ["Person"],
                "node_properties": [{"key": "count", "value": True, "type": "int64"}],
                "direction": "OUTGOING",
            },
            {
                "uid": "u1",
                "node_labels": ["Person"],
                "node_properties": [{"key": "amount", "value": True, "type": "NUMERIC"}],
                "direction": "OUTGOING",
            },
            {
                "uid": "u1",
                "node_labels": ["Person"],
                "node_properties": [{"key": "score", "value": "nan", "type": "FLOAT64"}],
                "direction": "OUTGOING",
            },
            {
                "uid": "u1",
                "node_labels": ["Person"],
                "node_properties": [{"key": "score", "value": "inf", "type": "float32"}],
                "direction": "OUTGOING",
            },
            {
                "uid": "u1",
                "node_labels": ["Person"],
                "node_properties": [{"key": "amount", "value": "NaN", "type": "numeric"}],
                "direction": "OUTGOING",
            },
            {
                "uid": "u1",
                "node_labels": ["Person"],
                "node_properties": [{"key": "score", "value": float("inf"), "type": "FLOAT64"}],
                "direction": "OUTGOING",
            },
            {
                "uid": "u1",
                "node_labels": ["Person"],
                "node_properties": [{"key": "flag", "value": "1 OR 1=1", "type": "bool"}],
                "direction": "OUTGOING",
            },
        ]

        for bad_request in invalid_requests:
            with self.subTest(bad_request=bad_request):
                with self.assertRaises(ValueError):
                    execute_node_expansion(
                        selector_dict=selector_dict,
                        graph="FinGraph",
                        request=bad_request,
                    )


class TestDictToSelector(unittest.TestCase):
    def test_dict_to_selector_omni(self):
        selector_dict = {
            "env": str(SpannerEnv.OMNI),
            "endpoint": "localhost:9010",
            "database": "test-db",
            "use_plain_text": True,
            "ca_certificate": None,
            "client_certificate": None,
            "client_key": None,
        }
        selector = dict_to_selector(selector_dict)
        self.assertEqual(selector.env, SpannerEnv.OMNI)
        self.assertEqual(selector.endpoint, "localhost:9010")
        self.assertEqual(selector.database, "test-db")
        self.assertTrue(selector.use_plain_text)


if __name__ == '__main__':
    unittest.main()
