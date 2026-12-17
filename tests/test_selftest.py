import unittest
from unittest import mock

from desk import selftest


class EditorTyping(unittest.TestCase):
    def setUp(self):
        self.run = mock.Mock()
        self.send = self.enterContext(mock.patch("desk.display.type_text"))
        self.enterContext(mock.patch("desk.display.wait_stable"))
        self.snapshot = self.enterContext(mock.patch("desk.a11y.snapshot"))
        clock = self.enterContext(mock.patch("desk.selftest.time"))
        clock.monotonic.side_effect = lambda: clock.sleep.call_count
        self.sleep = clock.sleep

    def type_windows(self, text):
        return selftest._type_in_editor(self.run, "document", text, "pl", windows=True)

    def test_slow_notepad_gets_the_next_key_only_after_the_previous_one_arrived(self):
        values = iter(["", "Ś", "ŚŹ", "ŚŹŻ"])

        def read(run):
            value = next(values)
            sent = "".join(call.args[1] for call in self.send.call_args_list)
            self.assertEqual(sent, value or "Ś")
            return {"nodes": [{"role": "document", "value": value}]}

        self.snapshot.side_effect = read
        self.assertEqual(self.type_windows("ŚŹŻ"), "3 characters")

    def test_lost_key_stops_the_line_and_reports_only_what_was_sent(self):
        self.snapshot.return_value = {"nodes": [{"role": "document", "value": "Ś"}]}
        with self.assertRaisesRegex(
            selftest.Failed, "sent 2 characters, editor holds 1: 'Ś'"
        ):
            self.type_windows("ŚŹŻ")
        self.assertEqual(self.send.call_count, 2)

    def test_wrong_letter_uses_only_the_time_left_after_a_slow_one(self):
        def read(run):
            value = (
                ""
                if self.sleep.call_count < 6
                else "Ś"
                if self.send.call_count == 1
                else "ŚZ"
            )
            return {"nodes": [{"role": "document", "value": value}]}

        self.snapshot.side_effect = read
        with self.assertRaisesRegex(selftest.Failed, "editor holds 2: 'ŚZ'"):
            self.type_windows("ŚŹŻ")
        self.assertEqual(self.sleep.call_count, 10)
        self.assertEqual(self.send.call_count, 2)

    def test_no_value_is_not_confirmation(self):
        self.snapshot.return_value = {"nodes": [{"role": "document", "value": None}]}
        with self.assertRaisesRegex(selftest.Failed, "no document with a value"):
            self.type_windows("ŚŹŻ")

    def test_linux_checks_the_whole_line_including_its_contents(self):
        self.snapshot.return_value = {"nodes": [{"role": "text", "value": "abc"}]}
        with self.assertRaisesRegex(
            selftest.Failed, "sent 3 characters, editor holds 3: 'abc'"
        ):
            selftest._type_in_editor(self.run, "text", "abć", "pl", windows=False)
        self.send.assert_called_once_with(self.run.dom(), "abć", layout="pl")
