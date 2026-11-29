# SPDX-License-Identifier: AGPL-3.0-only
"""Message history: saved by the bridge and sent again when the app connects."""

import asyncio
import json
import os
import stat
import unittest

from meshtastic.protobuf import mesh_pb2, portnums_pb2

from meshpoint_bridge import (
    BROADCAST, EXIT_CONFIG, NONCE_ONLY_CONFIG, NONCE_ONLY_NODES, ConfigError, MessageHistory, load_settings,
)
from tests.test_admin_replies import MY_NUM
from tests.test_favorites import StateDirTestCase
from tests.test_settings_and_access import FakeClient, bridge, make_args

FRIEND, STRANGER = 0x11223344, 0x55667788


def message(n, sender=FRIEND, to=MY_NUM, channel="Test/08", index=0):
    return {"id": n, "from": sender, "to": to, "index": index,
            "channel": channel if to == BROADCAST else None,
            "time": 1_700_000_000 + n, "text": "message %d" % n, "reply_id": 0, "emoji": 0}


def ids(items):
    return [e["id"] for e, _ in items]


class HistoryCase(StateDirTestCase):
    def history(self, **kw):
        return MessageHistory(self.dir, **kw)

    @property
    def history_path(self):
        return os.path.join(self.dir, "messages.json")


class LimitTests(HistoryCase):
    def test_defaults_per_conversation_count_own_messages(self):
        h = self.history()
        for n in range(1, 101):  # alternating: every second message is mine
            mine = n % 2 == 0
            h.add(message(n, MY_NUM if mine else FRIEND, FRIEND if mine else MY_NUM))
        for n in range(101, 151):
            mine = n % 2 == 0
            h.add(message(n, MY_NUM if mine else STRANGER, STRANGER if mine else MY_NUM))
        for n in range(151, 201):
            h.add(message(n, MY_NUM if n % 2 == 0 else FRIEND, BROADCAST))
        got = ids(h.select(MY_NUM, {FRIEND}, {"Test/08": 0}))
        self.assertEqual(got, list(range(61, 101)) + list(range(147, 151)) + list(range(176, 201)))

    def test_each_channel_has_its_own_count(self):
        h = self.history(channel_limit=2)
        for n in range(1, 7):
            h.add(message(n, to=BROADCAST, channel="A/01" if n % 2 else "B/02"))
        self.assertEqual(ids(h.select(MY_NUM, set(), {"A/01": 0, "B/02": 1})), [3, 4, 5, 6])

    def test_favoriting_later_shows_the_saved_messages(self):
        h = self.history(favorite_dm_limit=5, other_dm_limit=2)
        for n in range(1, 9):
            h.add(message(n))
        self.assertEqual(ids(h.select(MY_NUM, set(), {})), [7, 8])
        self.assertEqual(ids(h.select(MY_NUM, {FRIEND}, {})), [4, 5, 6, 7, 8])

    def test_sent_in_time_order_across_conversations(self):
        h = self.history()
        h.add(message(3, to=BROADCAST))
        h.add(message(1))
        h.add(message(2, STRANGER))
        self.assertEqual(ids(h.select(MY_NUM, set(), {"Test/08": 0})), [1, 2, 3])

    def test_channel_messages_follow_the_channel_to_its_current_index(self):
        h = self.history()
        h.add(message(1, to=BROADCAST, channel="A/01", index=0))
        h.add(message(2, to=BROADCAST, channel="Gone/02", index=1))
        self.assertEqual([(e["id"], i) for e, i in h.select(MY_NUM, set(), {"A/01": 3})], [(1, 3)])

    def test_zero_turns_a_kind_off(self):
        h = self.history(channel_limit=0, favorite_dm_limit=3, other_dm_limit=0)
        h.add(message(1, to=BROADCAST))
        h.add(message(2))
        h.add(message(3, STRANGER))
        self.assertEqual(ids(h.select(MY_NUM, {FRIEND}, {"Test/08": 0})), [2])

    def test_messages_from_an_earlier_node_id_are_not_sent(self):
        h = self.history()
        h.add(message(1, to=0x0BADF00D))
        self.assertEqual(h.select(MY_NUM, {FRIEND}, {}), [])


class StorageTests(HistoryCase):
    def saved_ids(self):
        with open(self.history_path) as f:
            return [e["id"] for e in json.load(f)["messages"]]

    def test_survives_a_restart_and_is_private(self):
        self.history().add(message(1))
        self.assertEqual(ids(self.history().select(MY_NUM, set(), {})), [1])
        self.assertEqual(stat.S_IMODE(os.stat(self.history_path).st_mode), 0o600)

    def test_the_same_packet_is_saved_once(self):
        h = self.history()
        h.add(message(1))
        h.add(message(1))
        self.assertEqual(self.saved_ids(), [1])

    def test_lowering_a_limit_removes_messages_from_disk(self):
        h = self.history()
        for n in range(1, 6):
            h.add(message(n, to=BROADCAST))
        self.history(channel_limit=2)
        self.assertEqual(self.saved_ids(), [4, 5])

    def test_unreadable_file_is_left_alone(self):
        for text in ("not json", '{"messages": [{"id": "x"}]}', "[]"):
            with self.subTest(text):
                self.write("{}")  # creates the folder
                with open(self.history_path, "w") as f:
                    f.write(text)
                with self.assertLogs(level="ERROR"):
                    h = self.history()
                h.add(message(1))
                with open(self.history_path) as f:
                    self.assertEqual(f.read(), text)

    def test_failed_save_keeps_the_messages_in_memory(self):
        self.write("{}")
        h = self.history()
        os.mkdir(self.history_path)  # the file cannot be written over a folder
        with self.assertLogs(level="WARNING"):
            h.add(message(1))
        self.assertEqual(ids(h.select(MY_NUM, set(), {})), [1])

    def test_without_a_state_folder_nothing_is_kept(self):
        h = MessageHistory()
        h.add(message(1))
        self.assertEqual(h.messages, [])


class BridgeCase(HistoryCase):
    def bridge(self, **kw):
        b = super().bridge(**kw)
        b.slots = {0: ("Test", b"\x01", True, 8), 1: ("Off", b"\x01", False, 9)}
        b.hash_to_idx = {8: 0}
        return b

    @staticmethod
    def event(n, source=FRIEND, dest=MY_NUM, **kw):
        d = {"packet_type": "text", "packet_id": "%08x" % n, "source_id": "%08x" % source,
             "destination_id": "%08x" % dest, "decoded_payload": {"text": "hi %d" % n},
             "timestamp": "2026-01-01T00:00:%02d+00:00" % n, "channel_hash": 8 if dest == BROADCAST else 0,
             "signal": {"rssi": -80, "snr": 5}}
        d.update(kw)
        return {"type": "packet", "data": d}


class RecordingTests(BridgeCase):
    def saved(self, b):
        return [(e["id"], e["from"], e["to"], e["channel"]) for e in b.history.messages]

    def test_received_messages_are_saved_once(self):
        b = self.bridge()
        for ev in (self.event(1), self.event(1), self.event(2, dest=BROADCAST)):
            asyncio.run(b.on_event(ev))
        self.assertEqual(self.saved(b), [(1, FRIEND, MY_NUM, None), (2, FRIEND, BROADCAST, "Test/08")])

    def test_unknown_channel_and_other_peoples_dms_are_not_saved(self):
        b = self.bridge()
        asyncio.run(b.on_event(self.event(1, dest=BROADCAST, channel_hash=99)))
        asyncio.run(b.on_event(self.event(2, dest=STRANGER)))
        self.assertEqual(b.history.messages, [])

    def send(self, b, n, to=FRIEND, status=200):
        async def call(*a, **kw):
            return status, '{"packet_id": "%08x"}' % (n + 1000)
        b.call = call
        pkt = mesh_pb2.MeshPacket(to=to, id=n, want_ack=True)
        pkt.decoded.portnum = portnums_pb2.TEXT_MESSAGE_APP
        pkt.decoded.payload = b"mine"
        asyncio.run(b.handle_tx(FakeClient(), pkt))

    def test_messages_sent_from_the_app_keep_the_apps_packet_id(self):
        b = self.bridge()
        self.send(b, 1)
        self.send(b, 2, to=BROADCAST)
        self.assertEqual(self.saved(b), [(1, MY_NUM, FRIEND, None), (2, MY_NUM, BROADCAST, "Test/08")])

    def test_failed_and_receive_only_sends_are_not_saved(self):
        b = self.bridge()
        self.send(b, 1, status=500)
        b.rx_only = True
        self.send(b, 2)
        self.assertEqual(b.history.messages, [])


class ReplayTests(BridgeCase):
    def connect(self, b, nonce=NONCE_ONLY_NODES):
        c = FakeClient()
        asyncio.run(b.send_config(c, nonce))
        return c

    @staticmethod
    def texts(c):
        return [fr.packet for fr in c.sent
                if fr.HasField("packet") and fr.packet.decoded.portnum == portnums_pb2.TEXT_MESSAGE_APP]

    def test_sent_after_the_node_list_as_old_packets(self):
        asyncio.run(self.bridge().on_event(self.event(1)))
        c = self.connect(self.bridge())  # after a restart
        kinds = [fr.WhichOneof("payload_variant") for fr in c.sent]
        self.assertLess(kinds.index("config_complete_id"), kinds.index("packet"))
        pkt, = self.texts(c)
        self.assertEqual((getattr(pkt, "from"), pkt.to, pkt.id, pkt.decoded.payload),
                         (FRIEND, MY_NUM, 1, b"hi 1"))
        self.assertEqual(pkt.rx_time, 1_767_225_601)
        self.assertEqual((pkt.rx_rssi, pkt.rx_snr), (0, 0))
        self.assertEqual(pkt.transport_mechanism, mesh_pb2.MeshPacket.TRANSPORT_LORA)

    def test_sent_on_every_connection_but_not_with_settings_only(self):
        b = self.bridge()
        asyncio.run(b.on_event(self.event(1)))
        self.assertEqual(self.texts(self.connect(b, NONCE_ONLY_CONFIG)), [])
        for _ in range(2):
            self.assertEqual([p.id for p in self.texts(self.connect(b))], [1])

    def test_disabled_channel_is_not_sent(self):
        b = self.bridge()
        asyncio.run(b.on_event(self.event(1, dest=BROADCAST)))
        b.slots = {0: ("Test", b"\x01", False, 8)}
        self.assertEqual(self.texts(self.connect(b)), [])

    def test_senders_are_resent_so_last_heard_stays_current(self):
        b = self.bridge()
        asyncio.run(b.on_event(self.event(1)))
        b.nodes[FRIEND] = {"last_heard": "2026-02-01T00:00:00+00:00"}
        c = self.connect(b)
        last = c.sent[-1].node_info
        self.assertEqual((last.num, last.last_heard), (FRIEND, 1_769_904_000))

    def test_recipient_of_my_message_is_sent_first(self):
        b = self.bridge(max_nodes=0)  # the recipient is not in the node list
        b.nodes[STRANGER] = {"node_id": "%08x" % STRANGER, "long_name": "Known Name"}
        b.history.add(message(1, MY_NUM, STRANGER))
        c = self.connect(b)
        order = [fr.node_info.num if fr.HasField("node_info") else "text"
                 for fr in c.sent if fr.HasField("node_info") or fr.HasField("packet")]
        self.assertEqual(order, [STRANGER, "text"])
        self.assertEqual(c.sent[-2].node_info.user.long_name, "Known Name")

    def test_my_message_to_an_unknown_node_waits_until_it_is_known(self):
        b = self.bridge()
        b.history.add(message(1, MY_NUM, STRANGER))
        self.assertEqual(self.texts(self.connect(b)), [])

    def test_older_dm_partners_are_looked_up(self):
        b = self.bridge()
        b.history.add(message(1, MY_NUM, STRANGER))
        calls = []

        async def call(method, path, **kw):
            calls.append(path)
            return 200, '{"node_id": "55667788"}'

        b.call = call
        asyncio.run(b.fetch_missing_favorites())
        self.assertEqual(calls, ["/api/nodes/55667788"])
        self.assertEqual([p.id for p in self.texts(self.connect(b))], [1])


class HistorySettingTests(unittest.TestCase):
    def load(self, environ, **kw):
        return load_settings(make_args(**kw), environ=environ)

    def test_defaults_and_overrides(self):
        a = self.load({})
        self.assertEqual((a.channel_history, a.favorite_dm_history, a.other_dm_history), (25, 40, 4))
        a = self.load({"BRIDGE_CHANNEL_HISTORY": "5", "BRIDGE_FAVORITE_DM_HISTORY": "6",
                       "BRIDGE_OTHER_DM_HISTORY": "0"}, channel_history=7)
        self.assertEqual((a.channel_history, a.favorite_dm_history, a.other_dm_history), (7, 6, 0))

    def test_settings_reach_the_history(self):
        h = bridge(channel_history=1, favorite_dm_history=2, other_dm_history=3).history
        self.assertEqual((h.channel_limit, h.favorite_dm_limit, h.other_dm_limit), (1, 2, 3))

    def test_bad_values_are_config_errors(self):
        for key in ("BRIDGE_CHANNEL_HISTORY", "BRIDGE_FAVORITE_DM_HISTORY", "BRIDGE_OTHER_DM_HISTORY"):
            for value in ("-1", "many"):
                with self.subTest(key=key, value=value):
                    with self.assertRaises(ConfigError) as cm:
                        self.load({key: value})
                    self.assertEqual(cm.exception.code, EXIT_CONFIG)


if __name__ == "__main__":
    unittest.main()
