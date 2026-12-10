import json
import random
import unittest
from dataclasses import FrozenInstanceError
from itertools import permutations

from netizen_cli.process_messages import (
    CONTENT_LIMIT, EVENT_LIMIT, ITEM_TEXT_LIMIT, StepItem, TextItem, ToolItem, build_items, finish_items, item_events,
)


T = 1_800_000_000


class ItemProjection(unittest.TestCase):
    def test_first_observation_and_first_finish_are_stable_including_clock_rollback(self):
        item = ToolItem("tool", "安全操作", T)
        self.assertIsNone(item.finished_at)
        first = item_events((item,))
        self.assertEqual([e["event_type"] for e in first], ["TOOL_CALL_START"])
        for finish_at in (T - 1, T, T + 2):
            done = item.finish(finish_at)
            self.assertEqual(done.finished_at, max(T, finish_at))
            self.assertIs(done.finish(T + 200), done)
            self.assertEqual(item_events((done,))[0], first[0])
            self.assertEqual(item_events((done,)), item_events((done.finish(T + 200),)))
        with self.assertRaises(FrozenInstanceError):
            item.text = "其他"

    def test_tiebreak_is_stable_across_input_order_and_preserves_pairs_and_triples(self):
        items = (ToolItem("t", "读", T, T), StepItem("s", "核查", T, T),
                 TextItem("c", "记录", T, T))
        expected = ["TEXT_MESSAGE_START", "TEXT_MESSAGE_CONTENT", "TEXT_MESSAGE_END",
                    "STEP_STARTED", "STEP_FINISHED", "TOOL_CALL_START", "TOOL_CALL_END"]
        baseline = item_events(items)
        self.assertEqual([e["event_type"] for e in baseline], expected)
        for order in permutations(items):
            self.assertEqual(item_events(order), baseline)

    def test_cap_keeps_all_running_and_most_recently_finished_items(self):
        running = (ToolItem("running", "运行", T - 1), StepItem("step", "进行中", T - 5))
        finished = tuple(ToolItem(str(i), str(i), T - i, T + i) for i in range(30))
        selected = build_items((*finished, *running))
        self.assertEqual(set(selected), {*running, *finished[-23:]})
        self.assertEqual(selected, build_items((*running, *reversed(finished))))
        final = finish_items((*running, *finished), T + 2)
        self.assertEqual({i.item_id for i in final}, {i.item_id for i in selected})
        self.assertTrue(all(i.finished_at is not None for i in final))
        self.assertEqual(finish_items(final, T + 200), final)
        self.assertEqual(len(item_events(final)), EVENT_LIMIT)

    def test_full_running_list_has_no_finished_slots(self):
        running = tuple(ToolItem(f"tool-{i:02}", "工具", T) for i in range(26))
        self.assertEqual(build_items((*running, TextItem("text", "进展", T, T))), running[:25])
        with self.assertRaises(ValueError):
            build_items((running[0], running[0].finish(T)))

    def test_running_overflow_keeps_oldest_and_admits_next_when_a_slot_opens(self):
        # Items 24 and 25 straddle the window at the same second.
        running = [ToolItem(f"tool-{i:02}", "运行", T + i // 2) for i in range(27)]
        self.assertEqual(build_items(running[::-1]), tuple(running[:25]))
        final = finish_items(running[::-1], T + 100)
        self.assertEqual(final, tuple(item.finish(T + 100) for item in running[:25]))

        running[0] = running[0].finish(T + 100)
        self.assertEqual(build_items(running[::-1]), tuple(running[1:26]))

    def test_window_rolls_between_writes_while_an_old_tool_waits_for_its_end(self):
        running = ToolItem("old-tool", "运行", T)
        items = [TextItem(f"text-{i}", "进展", T + i, T + i) for i in range(16)]
        for first in range(4):
            window = build_items([running, *items])
            self.assertEqual({i.item_id for i in window},
                             {"old-tool", *(f"text-{i}" for i in range(first, first + 16))})
            items.append(TextItem(f"text-{first + 16}", "新进展", T + first + 16, T + first + 16))
        final = item_events([running.finish(T + 100), *items])
        self.assertEqual([e["event_type"] for e in final if "toolCallId" in json.loads(e["content"])],
                         ["TOOL_CALL_START", "TOOL_CALL_END"])

    def test_finished_window_stops_at_first_item_that_does_not_fit(self):
        recent = tuple(TextItem(f"text-{i}", "进展", T + i, T + i) for i in range(1, 17))
        next_text = TextItem("next", "进展", T, T)
        older_tool = ToolItem("older", "操作", T - 1, T - 1)
        self.assertEqual(build_items((older_tool, next_text, *recent)), recent)

    def test_mixed_windows_fit_before_and_after_completion(self):
        rng = random.Random(107)
        for count in (0, 1, *range(15, 28), 50):
            for sample in range(8):
                with self.subTest(count=count, sample=sample):
                    items = []
                    for i in range(count):
                        kind = rng.choice((ToolItem, StepItem, TextItem))
                        start = T + rng.randrange(4)
                        finished = start + rng.randrange(4) if kind is TextItem or rng.randrange(2) else None
                        items.append(kind(str(i), str(i), start, finished))
                    selected = build_items(items)
                    if sum(len(item_events((item.finish(T + 10),))) for item in items) <= EVENT_LIMIT:
                        self.assertCountEqual(selected, items)
                    rng.shuffle(items)
                    self.assertEqual(build_items(items), selected)
                    self.assertEqual(build_items(selected), selected)
                    self.assertLessEqual(len(item_events(items)), EVENT_LIMIT)
                    closed = finish_items(items, T + 10)
                    self.assertEqual(closed, tuple(item.finish(T + 10) for item in selected))
                    self.assertEqual(build_items(closed), closed)
                    self.assertLessEqual(len(item_events(closed)), EVENT_LIMIT)

    def test_clips_visible_text_to_300_including_ellipsis(self):
        for char in ("字", "🍎", '"', "\\", "\n"):
            for size in (299, 300, 301, 3000):
                text = char * size
                items = (ToolItem("tool", text, T, T), StepItem("step", text, T, T), TextItem("text", text, T, T))
                wire = [json.loads(e["content"]) for e in item_events(items)]
                labels = [value for e in wire for field, value in e.items() if field in ("toolCallName", "stepName", "delta")]
                label = text if size <= ITEM_TEXT_LIMIT else text[:299] + "…"
                self.assertEqual(labels, [label] * 4)

    def test_normalizes_item_text_at_construction_and_preserves_paired_step_names_on_resend(self):
        raw = "甲\x1f乙\r\n丙\t丁"
        expected = "甲\uFFFD乙\n丙    丁"
        step = StepItem("step", raw, T)
        for item in (step, ToolItem("tool", raw, T), TextItem("text", raw, T, T)):
            self.assertEqual(item.text, expected)

        start, = item_events((step,))
        final = finish_items((step,), T + 1)
        pair = item_events(final)
        self.assertEqual(pair[0], start)
        self.assertEqual([json.loads(event["content"])["stepName"] for event in pair], [expected, expected])
        self.assertEqual(item_events(finish_items(final, T + 2)), pair)

    def test_maximum_serialized_event_for_each_item_type(self):
        # After normalization each text character needs at most two inner JSON characters.
        for item_type, event_type, maximum in ((ToolItem, "TOOL_CALL_START", 692),
                                               (StepItem, "STEP_FINISHED", 638),
                                               (TextItem, "TEXT_MESSAGE_CONTENT", 689)):
            for char in ('"', "\\", "\n"):
                with self.subTest(item_type=item_type.__name__, char=char):
                    item = item_type("id", char * ITEM_TEXT_LIMIT, T, T)
                    largest = max(item_events((item,)), key=lambda event: len(event["content"]))
                    self.assertEqual((largest["event_type"], len(largest["content"])), (event_type, maximum))
                    oversized = item_type("id", char * (ITEM_TEXT_LIMIT + 1), T, T)
                    self.assertTrue(all(len(e["content"]) <= maximum for e in item_events((oversized,))))
            self.assertLessEqual(maximum, CONTENT_LIMIT)

    def test_10_digit_seconds_and_ordering_are_validated(self):
        for bad in (True, T + 0.1, 999_999_999, 10_000_000_000):
            with self.assertRaises(ValueError):
                StepItem("x", "步骤", bad)
            with self.assertRaises(ValueError):
                StepItem("x", "步骤", T).finish(bad)
        with self.assertRaises(ValueError):
            TextItem("x", "文字", T + 1, T)
        with self.assertRaises(ValueError):
            TextItem("x", "文字", T, None)
        with self.assertRaises(ValueError):
            StepItem("", "步骤", T)
        with self.assertRaises(ValueError):
            ToolItem("tool", {"raw": "payload"}, T)
