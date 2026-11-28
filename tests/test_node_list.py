# SPDX-License-Identifier: AGPL-3.0-only
"""The node list sent on connect: every favorite plus the most recently heard other nodes."""

import asyncio
import unittest

from meshpoint_bridge import (
    DEFAULT_MAX_NODES, EXIT_CONFIG, NONCE_ONLY_CONFIG, NONCE_ONLY_NODES, ConfigError, load_settings,
)
from tests.test_settings_and_access import FakeClient, bridge, make_args


def filled_bridge(count, favorites=(), **settings):
    """A bridge knowing nodes 1..count; a higher number was heard more recently."""
    b = bridge(**settings)
    b.nodes = {n: {"node_id": "%08x" % n, "last_heard": 1_700_000_000 + n} for n in range(1, count + 1)}
    b.favorites.nums = set(favorites)
    return b


def sent_nodes(b, nonce=NONCE_ONLY_NODES):
    c = FakeClient()
    asyncio.run(b.send_config(c, nonce))
    return [fr.node_info for fr in c.sent if fr.HasField("node_info")]


class NodeListTests(unittest.TestCase):
    def test_only_the_most_recently_heard_are_sent(self):
        nums = [ni.num for ni in sent_nodes(filled_bridge(DEFAULT_MAX_NODES + 50))]
        self.assertEqual(DEFAULT_MAX_NODES, 350)
        self.assertEqual(set(nums), set(range(51, DEFAULT_MAX_NODES + 51)))
        self.assertEqual(len(nums), DEFAULT_MAX_NODES)

    def test_old_favorites_are_sent_on_top_of_the_limit(self):
        nodes = sent_nodes(filled_bridge(DEFAULT_MAX_NODES + 50, favorites={1, 2}))
        self.assertEqual(len(nodes), DEFAULT_MAX_NODES + 2)
        self.assertEqual({ni.num for ni in nodes if ni.is_favorite}, {1, 2})

    def test_recent_favorites_do_not_use_up_the_limit(self):
        newest = DEFAULT_MAX_NODES + 50
        nums = {ni.num for ni in sent_nodes(filled_bridge(newest, favorites={newest}))}
        self.assertEqual(nums, set(range(50, newest + 1)))

    def test_short_list_is_sent_whole(self):
        self.assertEqual(len(sent_nodes(filled_bridge(3))), 3)

    def test_age_uses_the_time_not_the_order_learned(self):
        b = filled_bridge(DEFAULT_MAX_NODES + 1)
        b.nodes[1]["last_heard"] = "2026-01-01T00:00:00+00:00"  # now the newest
        b.nodes[2]["last_heard"] = None
        nums = {ni.num for ni in sent_nodes(b)}
        self.assertIn(1, nums)
        self.assertNotIn(2, nums)

    def test_settings_only_request_sends_just_this_node(self):
        b = filled_bridge(5, favorites={1})
        b.my_num = 99
        self.assertEqual([ni.num for ni in sent_nodes(b, NONCE_ONLY_CONFIG)], [99])

    def test_limit_follows_the_setting(self):
        nums = {ni.num for ni in sent_nodes(filled_bridge(10, max_nodes=3))}
        self.assertEqual(nums, {8, 9, 10})

    def test_zero_sends_only_favorites(self):
        nums = [ni.num for ni in sent_nodes(filled_bridge(10, favorites={2}, max_nodes=0))]
        self.assertEqual(nums, [2])

    def test_longer_list_is_requested_only_when_needed(self):
        for max_nodes, path in ((350, "/api/nodes"), (499, "/api/nodes"),
                                (500, "/api/nodes?limit=501"), (1000, "/api/nodes?limit=1001")):
            with self.subTest(max_nodes):
                b, calls = bridge(max_nodes=max_nodes), []

                async def get_json(p):
                    calls.append(p)
                    return []

                b.get_json = get_json
                asyncio.run(b.poll_nodes())
                self.assertEqual(calls, [path])


class MaxNodesSettingTests(unittest.TestCase):
    def load(self, environ, **kw):
        return load_settings(make_args(**kw), environ=environ)

    def test_default_file_value_and_command_line(self):
        self.assertEqual(self.load({}).max_nodes, 350)
        self.assertEqual(self.load({"BRIDGE_MAX_NODES": "0"}).max_nodes, 0)
        self.assertEqual(self.load({"BRIDGE_MAX_NODES": "100"}, max_nodes=200).max_nodes, 200)

    def test_bad_values_are_config_errors(self):
        for value in ("-1", "lots", "3.5"):
            with self.subTest(value):
                with self.assertRaises(ConfigError) as cm:
                    self.load({"BRIDGE_MAX_NODES": value})
                self.assertEqual(cm.exception.code, EXIT_CONFIG)


if __name__ == "__main__":
    unittest.main()
