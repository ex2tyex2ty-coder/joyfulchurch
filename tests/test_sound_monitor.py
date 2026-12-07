import ast
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from audio_requests import AudioAccessError, AudioError, AudioStore
from audio_sync import read_snapshot


def make_monitor(store, session):
    # Drive successive fragment ticks with a session-local Streamlit substitute.
    source = Path(__file__).resolve().parents[1] / "audio_ui.py"
    module = ast.parse(source.read_text(encoding="utf-8"))
    selected = {"engineer_access", "stop_cross_page_monitor", "cross_page_sound_alerts"}
    module.body = [node for node in module.body if getattr(node, "name", None) in selected]
    for node in module.body:
        node.decorator_list = []
    namespace = {
        "st": SimpleNamespace(session_state=session, info=Mock(), warning=Mock(), caption=Mock()),
        "AudioError": AudioError, "AudioAccessError": AudioAccessError, "time": time,
        "secret": lambda _: "test", "store_for": lambda _: store, "desk_alerts": Mock(),
    }
    exec(compile(module, str(source), "exec"), namespace)
    return namespace["cross_page_sound_alerts"]


class MonitorStopTest(unittest.TestCase):
    def setUp(self):
        self.session = dict(sound_monitor_room="room", sound_monitor_enabled=True,
                            sound_monitor_choice=True, sound_engineer_until=time.time() + 3600)
        self.store = Mock()
        self.tick = make_monitor(self.store, self.session)

    def test_closed_expired_and_deleted_rooms_stop_further_reads(self):
        for room in (dict(closed=1, expires_at=time.time()+60),
                     dict(closed=0, expires_at=time.time()-1), None):
            with self.subTest(room=room):
                self.session.update(sound_monitor_enabled=True, sound_monitor_choice=True)
                self.store.reset_mock()
                self.store.conversations.side_effect = AudioAccessError("removed") if room is None else None
                self.store.conversations.return_value = (room, [])
                self.tick()
                self.tick()
                self.store.conversations.assert_called_once_with("room")
                self.assertFalse(self.session["sound_monitor_enabled"])
                self.assertNotIn("sound_monitor_choice", self.session)

    def test_temporary_failure_retries_and_expired_login_stops(self):
        self.store.conversations.side_effect = [
            AudioError("disconnected"), (dict(closed=0, expires_at=time.time()+60, label="room"), [])]
        self.tick()
        self.tick()
        self.assertTrue(self.session["sound_monitor_enabled"])
        self.session["sound_engineer_until"] = 0
        self.tick()
        self.assertFalse(self.session["sound_monitor_enabled"])
        self.assertEqual(self.store.conversations.call_count, 2)

    def test_close_preserves_history_and_stops_participant_polling(self):
        with tempfile.TemporaryDirectory() as folder:
            store = AudioStore(test_sqlite_path=str(Path(folder) / "room.db"))
            store.setup()
            store.create_room("test", "entry-code", "room")
            store.join_room("room", "singer", "participant-token")
            store.send("participant-token", "more monitor", "request")
            state = {}
            args = dict(identity="participant-token", desk=False, engineer_until=0)
            now = time.time()
            read_snapshot(store, state, now=now, **args)
            store.close_room("room")
            room, thread = read_snapshot(store, state, now=now+5, **args)
            self.assertTrue(room["closed"])
            self.assertTrue(thread["events"])
            self.assertTrue(state["stopped"])
            store.conversation_stamp = Mock(side_effect=AssertionError("unexpected database read"))
            read_snapshot(store, state, now=now+12, **args)
