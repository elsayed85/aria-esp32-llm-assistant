"""Long-term memory: the store, its semantic recall, the prompt injection, and the tools.

The embedder is faked with a small concept map rather than mocked away, because the property
worth testing is the one word matching can't do: finding "prefers tea over coffee" from "what do
I drink?", which shares no words with it. Every test that doesn't pass an embedder is exercising
the degraded path on purpose — that's the path a missing key or a dead network produces.
"""
import tempfile
import time
import unittest
from pathlib import Path

from server.brain.llm import Brain
from server.memory import MemoryStore, openai_embedder
from server.store import Database
from server.tools.memory import ForgetTool, RecallTool, RememberTool

#: word -> concept dimension. Words in the same dimension are "about the same thing", so a query
#: can match a memory it shares no vocabulary with.
CONCEPTS = {
    "tea": 0, "coffee": 0, "drink": 0, "drinks": 0, "beverage": 0,
    "sam": 1, "partner": 1, "wife": 1, "called": 1,
    "nights": 2, "tuesdays": 2, "shift": 2, "works": 2, "schedule": 2,
}
DIMS = 4          # 3 concepts + one bucket for anything unrecognised


def fake_embed(texts):
    """Bag-of-concepts vectors. Unrecognised text lands in its own dimension, matching nothing."""
    out = []
    for text in texts:
        vec = [0.0] * DIMS
        for word in str(text).lower().replace(",", " ").replace("?", " ").split():
            dim = CONCEPTS.get(word.strip("'.\""))
            if dim is not None:
                vec[dim] += 1.0
        if not any(vec):
            vec[DIMS - 1] = 1.0
        out.append(vec)
    return out


def exploding_embed(texts):
    raise RuntimeError("no network")


class StoreBase(unittest.TestCase):

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self._tmp.name) / "aria.db")
        self.db.setup()

    def tearDown(self):
        self._tmp.cleanup()

    def store(self, embed=None, **kw):
        """A store on this test's own database — same file, so two stores share the rows."""
        return MemoryStore(self.db, embed=embed, **kw)

    def texts(self, items):
        return [i["text"] for i in items]


class Writing(StoreBase):

    def test_a_fact_is_stored_and_read_back(self):
        s = self.store()
        s.add("prefers tea over coffee")
        self.assertEqual(self.texts(s.items), ["prefers tea over coffee"])

    def test_whitespace_is_normalised(self):
        s = self.store()
        item = s.add("  prefers   tea\nover coffee  ")
        self.assertEqual(item["text"], "prefers tea over coffee")

    def test_nothing_to_store_is_refused(self):
        s = self.store()
        for empty in ("", "   ", None):
            self.assertIsNone(s.add(empty))
        self.assertEqual(s.items, [])

    def test_an_essay_is_truncated_to_a_fact(self):
        s = self.store()
        item = s.add("x" * 500)
        self.assertEqual(len(item["text"]), 300)

    def test_newest_first(self):
        s = self.store()
        s.add("first")
        s.add("second")
        self.assertEqual(self.texts(s.items), ["second", "first"])

    def test_a_repeat_refreshes_instead_of_duplicating(self):
        """Being told the same preference twice must not cost two prompt slots."""
        s = self.store()
        s.add("prefers tea")
        s.add("something else")
        s.add("prefers tea")
        self.assertEqual(self.texts(s.items), ["prefers tea", "something else"])

    def test_a_repeat_ignores_case(self):
        s = self.store()
        s.add("Prefers Tea")
        s.add("prefers tea")
        self.assertEqual(len(s.items), 1)

    def test_the_store_is_capped(self):
        s = self.store(limit=3)
        for i in range(6):
            s.add("fact %d" % i)
            time.sleep(0.001)          # distinct timestamps, so "newest" is unambiguous
        self.assertEqual(self.texts(s.items), ["fact 5", "fact 4", "fact 3"])

    def test_memories_survive_a_new_store_on_the_same_file(self):
        self.store().add("prefers tea over coffee")
        self.assertEqual(self.texts(self.store().items), ["prefers tea over coffee"])


class Forgetting(StoreBase):

    def test_forget_by_id(self):
        s = self.store()
        item = s.add("prefers tea")
        s.add("works nights")
        self.assertEqual(s.forget(str(item["id"]))["text"], "prefers tea")
        self.assertEqual(self.texts(s.items), ["works nights"])

    def test_forget_by_words(self):
        s = self.store()
        s.add("prefers tea over coffee")
        self.assertIsNotNone(s.forget("tea"))
        self.assertEqual(s.items, [])

    def test_forget_a_miss_reports_nothing(self):
        s = self.store()
        s.add("prefers tea")
        self.assertIsNone(s.forget("bicycles"))
        self.assertEqual(len(s.items), 1)

    def test_clear_returns_the_count(self):
        s = self.store()
        s.add("one")
        s.add("two")
        self.assertEqual(s.clear(), 2)
        self.assertEqual(s.items, [])


class PromptInjection(StoreBase):

    def test_an_empty_store_adds_nothing_to_the_prompt(self):
        self.assertEqual(self.store().prompt_block(), "")

    def test_the_newest_three_are_injected_by_default(self):
        s = self.store()
        for i in range(5):
            s.add("fact %d" % i)
            time.sleep(0.001)
        block = s.prompt_block()
        for wanted in ("fact 4", "fact 3", "fact 2"):
            self.assertIn(wanted, block)
        for unwanted in ("fact 1", "fact 0"):
            self.assertNotIn(unwanted, block)

    def test_the_block_tells_the_model_not_to_recite(self):
        """Otherwise it opens with "I remember you like tea!", which is the wrong texture."""
        s = self.store()
        s.add("prefers tea")
        self.assertIn("not recite", s.prompt_block().replace("do not", "not"))

    def test_the_injected_count_is_configurable(self):
        s = self.store(inject=1)
        s.add("older")
        time.sleep(0.001)
        s.add("newer")
        self.assertIn("newer", s.prompt_block())
        self.assertNotIn("older", s.prompt_block())


class SemanticRecall(StoreBase):

    def setUp(self):
        super().setUp()
        self.s = self.store(embed=fake_embed)
        self.s.add("prefers tea over coffee")
        self.s.add("partner is called Sam")
        self.s.add("works nights on Tuesdays")

    def test_a_query_finds_a_memory_it_shares_no_words_with(self):
        """The whole point of embeddings: "what do I drink" -> the tea fact."""
        hits = self.s.search("what do I drink")
        self.assertEqual(self.texts(hits)[0], "prefers tea over coffee")

    def test_unrelated_queries_match_nothing(self):
        self.assertEqual(self.s.search("bicycle maintenance"), [])

    def test_the_best_match_ranks_first(self):
        self.assertEqual(self.texts(self.s.search("my schedule"))[0], "works nights on Tuesdays")

    def test_an_empty_query_lists_everything(self):
        self.assertEqual(len(self.s.search("")), 3)

    def test_an_exact_word_still_wins_when_vectors_are_unconvinced(self):
        """A term the user actually said must not be lost to a cosine threshold."""
        self.s.add("licence plate is XYZ123")
        self.assertEqual(self.texts(self.s.search("XYZ123")), ["licence plate is XYZ123"])


class RecallWithoutEmbeddings(StoreBase):
    """The degraded path: no embedder, or one that fails."""

    def populate(self, s):
        s.add("prefers tea over coffee")
        s.add("works nights on Tuesdays")

    def test_no_embedder_falls_back_to_word_matching(self):
        s = self.store()
        self.populate(s)
        self.assertEqual(self.texts(s.search("tea")), ["prefers tea over coffee"])

    def test_word_matching_needs_every_word(self):
        s = self.store()
        self.populate(s)
        self.assertEqual(self.texts(s.search("tea nights")), [])

    def test_word_matching_spans_the_whole_fact(self):
        s = self.store()
        self.populate(s)
        self.assertEqual(self.texts(s.search("nights tuesdays")), ["works nights on Tuesdays"])

    def test_a_failing_embedder_does_not_break_recall(self):
        s = self.store(embed=exploding_embed)
        self.populate(s)
        self.assertEqual(self.texts(s.search("tea")), ["prefers tea over coffee"])

    def test_a_failing_embedder_still_stores_the_fact(self):
        s = self.store(embed=exploding_embed)
        s.add("prefers tea")
        self.assertEqual(self.texts(s.items), ["prefers tea"])

    def test_prompt_injection_works_without_embeddings(self):
        """The always-on half of memory must not depend on the network at all."""
        s = self.store(embed=exploding_embed)
        s.add("prefers tea")
        self.assertIn("prefers tea", s.prompt_block())

    def test_vectors_are_backfilled_once_embedding_works_again(self):
        offline = self.store(embed=exploding_embed)
        offline.add("prefers tea over coffee")
        online = self.store(embed=fake_embed)
        # First semantic search embeds the rows that were stored without a vector.
        self.assertEqual(self.texts(online.search("what do I drink")),
                         ["prefers tea over coffee"])


class Embedder(unittest.TestCase):

    def test_the_openai_embedder_unwraps_the_response(self):
        class Resp:
            data = [type("D", (), {"embedding": [1.0, 2.0]})()]

        class Client:
            class embeddings:
                @staticmethod
                def create(model, input):
                    assert list(input) == ["hello"]
                    return Resp()

        self.assertEqual(openai_embedder(Client())(["hello"]), [[1.0, 2.0]])

    def test_a_client_without_embeddings_raises_for_the_store_to_catch(self):
        class Stub:
            pass

        with self.assertRaises(AttributeError):
            openai_embedder(Stub())(["hello"])


class BrainUsesMemory(StoreBase):

    def brain(self, memory):
        return Brain(None, None, None, "model", 100, 3, "You are Aria.", "warm",
                     tz="UTC", city="Berlin", memory=memory)

    def test_memories_reach_the_system_prompt(self):
        s = self.store()
        s.add("prefers tea over coffee")
        self.assertIn("prefers tea over coffee", self.brain(s).system_prompt())

    def test_the_clock_line_is_still_there(self):
        s = self.store()
        s.add("prefers tea")
        self.assertIn("current local time", self.brain(s).system_prompt())

    def test_no_memory_configured_leaves_the_prompt_alone(self):
        self.assertIn("You are Aria.", self.brain(None).system_prompt())

    def test_a_new_conversation_does_not_erase_what_it_knows_about_you(self):
        """BOOT clears the transcript. It must not be a factory reset."""
        s = self.store()
        s.add("prefers tea over coffee")
        brain = self.brain(s)
        brain.history.append({"role": "user", "content": "hi"})
        brain.forget()
        self.assertEqual(brain.history, [])
        self.assertEqual(self.texts(s.items), ["prefers tea over coffee"])


class Tools(StoreBase):

    def setUp(self):
        super().setUp()
        self.s = self.store(embed=fake_embed)

    def test_remember_saves(self):
        self.assertIn("remember", RememberTool(self.s).run({"fact": "prefers tea"}).lower())
        self.assertEqual(self.texts(self.s.items), ["prefers tea"])

    def test_remember_with_nothing_asks(self):
        self.assertIn("?", RememberTool(self.s).run({"fact": "  "}))
        self.assertEqual(self.s.items, [])

    def test_recall_numbers_its_answers_so_forget_can_use_them(self):
        item = self.s.add("prefers tea over coffee")
        out = RecallTool(self.s).run({"about": "what do I drink"})
        self.assertIn("number %d" % item["id"], out)
        self.assertIn("prefers tea over coffee", out)

    def test_recall_on_an_empty_store_says_so(self):
        self.assertIn("no saved memories", RecallTool(self.s).run({}).lower())

    def test_recall_distinguishes_empty_store_from_no_match(self):
        self.s.add("prefers tea")
        self.assertIn("nothing saved about that",
                      RecallTool(self.s).run({"about": "bicycles"}).lower())

    def test_forget_one(self):
        self.s.add("prefers tea")
        self.assertIn("Forgotten", ForgetTool(self.s).run({"which": "tea"}))
        self.assertEqual(self.s.items, [])

    def test_forget_all(self):
        self.s.add("one")
        self.s.add("two")
        self.assertIn("all 2", ForgetTool(self.s).run({"which": "all"}))
        self.assertEqual(self.s.items, [])

    def test_forget_all_on_an_empty_store_is_honest(self):
        self.assertIn("no saved memories", ForgetTool(self.s).run({"which": "all"}).lower())

    def test_forget_a_miss_says_so(self):
        self.s.add("prefers tea")
        self.assertIn("couldn't find", ForgetTool(self.s).run({"which": "bicycles"}))
        self.assertEqual(len(self.s.items), 1)


if __name__ == "__main__":
    unittest.main()
