# SPDX-License-Identifier: AGPL-3.0-only
"""Favorites set in the app: saved by the bridge, marked in the node list, older ones looked up."""

import asyncio
import json
import os
import tempfile
import unittest

from meshtastic.protobuf import mesh_pb2

from meshpoint_bridge import Favorites
from tests.test_admin_replies import MY_NUM, admin_packet, remove_favorite, set_favorite
from tests.test_settings_and_access import FakeClient, bridge, routing_errors

NODE = 0x11223344  # the node set_favorite / remove_favorite name


class StateDirTestCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = os.path.join(tmp.name, "state")  # not created yet, like a first manual run
        self.path = os.path.join(self.dir, "favorites.json")

    def bridge(self, **kw):
        b = bridge(state_dir=self.dir, **kw)
        b.my_num = MY_NUM
        return b

    def write(self, text):
        os.makedirs(self.dir, exist_ok=True)
        with open(self.path, "w") as f:
            f.write(text)

    def saved(self):
        with open(self.path) as f:
            return json.load(f)["favorites"]


def send(b, pkt):
    c = FakeClient()
    asyncio.run(b.handle_tx(c, pkt))
    return c


class FavoriteRequestTests(StateDirTestCase):
    def test_favorite_is_saved_and_acknowledged(self):
        b = self.bridge()
        c = send(b, admin_packet(set_favorite))
        self.assertEqual(routing_errors(c), [mesh_pb2.Routing.NONE])
        self.assertEqual(self.saved(), ["!11223344"])
        self.assertTrue(b.nodeinfo(NODE).is_favorite)
        self.assertFalse(b.nodeinfo(0x55667788).is_favorite)

    def test_favorite_survives_a_restart(self):
        send(self.bridge(), admin_packet(set_favorite))
        self.assertTrue(self.bridge().nodeinfo(NODE).is_favorite)

    def test_removing_a_favorite_is_saved(self):
        b = self.bridge()
        send(b, admin_packet(set_favorite))
        c = send(b, admin_packet(remove_favorite))
        self.assertEqual(routing_errors(c), [mesh_pb2.Routing.NONE])
        self.assertEqual(self.saved(), [])
        self.assertFalse(b.nodeinfo(NODE).is_favorite)

    def test_repeating_a_favorite_is_acknowledged_without_rewriting(self):
        b = self.bridge()
        send(b, admin_packet(set_favorite))
        before = os.stat(self.path).st_ino
        c = send(b, admin_packet(set_favorite))
        self.assertEqual(routing_errors(c), [mesh_pb2.Routing.NONE])
        self.assertEqual(os.stat(self.path).st_ino, before)

    def test_saved_in_receive_only_mode(self):
        b = self.bridge()
        b.rx_only = True
        c = send(b, admin_packet(set_favorite))
        self.assertEqual(routing_errors(c), [mesh_pb2.Routing.NONE])
        self.assertEqual(self.saved(), ["!11223344"])

    def test_no_reply_when_none_requested(self):
        b = self.bridge()
        c = send(b, admin_packet(set_favorite, want_ack=False))
        self.assertEqual(routing_errors(c), [])
        self.assertEqual(self.saved(), ["!11223344"])

    def test_request_for_another_node_is_refused(self):
        pkt = admin_packet(set_favorite)
        pkt.to = 0x55667788
        c = send(self.bridge(), pkt)
        self.assertEqual(routing_errors(c), [mesh_pb2.Routing.NOT_AUTHORIZED])
        self.assertFalse(os.path.exists(self.path))

    def test_invalid_node_numbers_are_refused(self):
        for num in (0, 0xFFFFFFFF):
            with self.subTest(num):
                c = send(self.bridge(), admin_packet(lambda am: setattr(am, "set_favorite_node", num)))
                self.assertEqual(routing_errors(c), [mesh_pb2.Routing.NOT_AUTHORIZED])

    def test_refused_when_it_cannot_be_saved(self):
        with open(self.dir, "w"):  # a file where the folder should be
            pass
        with self.assertLogs("bridge", "WARNING"):
            b = self.bridge()
            c = send(b, admin_packet(set_favorite))
        self.assertEqual(routing_errors(c), [mesh_pb2.Routing.NOT_AUTHORIZED])
        self.assertFalse(b.nodeinfo(NODE).is_favorite)


class FavoritesFileTests(StateDirTestCase):
    def test_missing_file_means_no_favorites(self):
        f = Favorites(self.dir)
        self.assertTrue(f.usable)
        self.assertEqual(f.nums, set())

    def test_unreadable_file_is_left_alone(self):
        for text in ("not json", "[]", '{"favorites": "!11223344"}', '{"favorites": ["11223344"]}'):
            with self.subTest(text):
                self.write(text)
                with self.assertLogs("bridge", "ERROR"):
                    f = Favorites(self.dir)
                self.assertFalse(f.set(NODE, True))
                with open(self.path) as fh:
                    self.assertEqual(fh.read(), text)

    def test_no_temporary_files_are_left(self):
        Favorites(self.dir).set(NODE, True)
        self.assertEqual(os.listdir(self.dir), ["favorites.json"])


class OlderFavoriteTests(StateDirTestCase):
    """Favorites that /api/nodes (most recently heard only) does not return."""

    def poll(self, b, responses):
        calls = []

        async def request(method, path, **kw):
            calls.append(path)
            if path == "/api/nodes":
                return 200, "[]"
            status, body = responses[path]
            return status, json.dumps(body)

        b._request = request
        asyncio.run(b.poll_nodes())
        return calls

    def test_looked_up_once_and_added(self):
        self.write('{"favorites": ["!11223344"]}')
        b = self.bridge()
        responses = {"/api/nodes/11223344": (200, {"node_id": "11223344", "long_name": "Old friend"})}
        self.assertIn("/api/nodes/11223344", self.poll(b, responses))
        self.assertEqual(b.nodes[NODE]["long_name"], "Old friend")
        self.assertEqual(self.poll(b, responses), ["/api/nodes"])

    def test_unknown_node_is_not_asked_for_again(self):
        self.write('{"favorites": ["!11223344"]}')
        b = self.bridge()
        responses = {"/api/nodes/11223344": (404, {"detail": "Node not found"})}
        self.poll(b, responses)
        self.assertNotIn(NODE, b.nodes)
        self.assertEqual(self.poll(b, responses), ["/api/nodes"])

    def test_other_failures_are_retried_and_do_not_stop_polling(self):
        self.write('{"favorites": ["!11223344", "!55667788"]}')
        b = self.bridge()
        responses = {"/api/nodes/11223344": (500, {}),
                     "/api/nodes/55667788": (200, {"node_id": "55667788"})}
        self.poll(b, responses)
        self.assertIn(0x55667788, b.nodes)
        self.assertEqual(self.poll(b, responses), ["/api/nodes", "/api/nodes/11223344"])


if __name__ == "__main__":
    unittest.main()
