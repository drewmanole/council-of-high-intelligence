"""Protocol tests; no provider calls, credentials, or third-party packages."""

import copy
import json
from pathlib import Path
import random
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from council_runtime.protocol import (  # noqa: E402
    ReviewConflict,
    ReviewError,
    aggregate_rankings,
    anonymous_ballot,
    parse_ballot,
    parse_review,
    review_prompt,
    stage1_prompt,
)


def valid_review():
    return {
        "critiques": [
            {"label": "Response A", "assessment": "Locates a plausible defect; needs a reproduction."},
            {"label": "Response B", "assessment": "Gives a concrete failure scenario."},
        ],
        "ranking": ["Response B", "Response A"],
        "disagreements": [
            {
                "labels": ["Response A"],
                "issue": "Only one answer identifies a missing cancellation check.",
                "evidence_needed": "Inspect the caller and test cancellation during a retry.",
            }
        ],
    }


def ranked_review():
    review = valid_review()
    critiques = {item["label"]: item for item in review["critiques"]}
    return {
        "ranked_critiques": [critiques[label] for label in review["ranking"]],
        "disagreements": review["disagreements"],
    }


def repeat_key(review, key, copy_value):
    return json.dumps(review)[:-1] + ", " + json.dumps(key) + ": " + json.dumps(copy_value) + "}"


class AnonymizationTests(unittest.TestCase):
    def setUp(self):
        self.answers = [
            {
                "participant_id": "venice-seat",
                "model": "venice/kimi-k3-1-pro",
                "text": "As venice-seat using venice/kimi-k3-1-pro, I found a race in cache.go:34.",
            },
            {
                "participant_id": "google-seat",
                "model": "gemini-3-pro",
                "provider": "Google",
                "text": "My model: Gemini-3-pro\nGoogle's API needs a timeout.",
            },
            {
                "participant_id": "direct-seat",
                "model": "vendor/model-v1",
                "identity_aliases": ["Vendor Research"],
                "text": "By Vendor Research. The direct-seat answer should mention context.Context.",
            },
        ]

    def test_shuffle_mapping_and_redaction_do_not_modify_answers(self):
        original = copy.deepcopy(self.answers)
        visible, mapping = anonymous_ballot(self.answers, random.Random(7))
        self.assertEqual(self.answers, original)
        self.assertEqual(list(mapping), ["Response A", "Response B", "Response C"])
        self.assertNotEqual(list(mapping.values()), [x["participant_id"] for x in self.answers])
        self.assertEqual(set(mapping.values()), {x["participant_id"] for x in self.answers})
        by_author = {mapping[item["label"]]: item["text"] for item in visible}
        self.assertEqual(by_author, {
            "venice-seat": "As [identity removed], I found a race in cache.go:34.",
            "google-seat": "My model: [identity removed]\nGoogle's API needs a timeout.",
            "direct-seat": "By [identity removed]. The direct-seat answer should mention context.Context.",
        })
        self.assertTrue(all(set(item) == {"label", "text"} for item in visible))

    def test_identity_matching_does_not_replace_substrings(self):
        visible, _ = anonymous_ballot([
            {"participant_id": "seat-kimi", "model": "kimi", "text": "I am kimiko. As kimi.go is code, read a-kimi-b."}
        ], random.Random(1))
        self.assertEqual(visible[0]["text"], "I am kimiko. As kimi.go is code, read a-kimi-b.")

    def test_sentence_punctuation_does_not_leak_authorship(self):
        visible, _ = anonymous_ballot([
            {"participant_id": "seat-kimi", "model": "vendor/kimi", "text": "I am seat-kimi. I'm Kimi from vendor!"}
        ], random.Random(1))
        self.assertEqual(visible[0]["text"], "I am [identity removed]. I'm [identity removed]!")

    def test_supported_model_family_self_identification_is_removed(self):
        visible, _ = anonymous_ballot([
            {"participant_id": "google-seat", "model": "gemini-3.8-flash", "provider": "google",
             "text": "I am Gemini. As Google Gemini I see a race in gemini_client.go."},
            {"participant_id": "venice-seat", "model": "venice/kimi-k3-1-pro",
             "text": "As Kimi/Moonshot/Venice I inspected kimi_client and moonshot_adapter."},
            {"participant_id": "api-seat", "model": "gpt-4.1",
             "text": "I am ChatGPT, developed by OpenAI. Check openai_api.go."},
        ], random.Random(2))
        combined = "\n".join(item["text"] for item in visible)
        for phrase in ["I am Gemini", "Google Gemini", "As Kimi", "/Moonshot/", "/Venice", "ChatGPT", "OpenAI"]:
            self.assertNotIn(phrase, combined)
        self.assertIn("gemini_client.go", combined)
        self.assertIn("kimi_client", combined)
        self.assertIn("moonshot_adapter", combined)

    def test_service_arguments_quotes_and_code_are_preserved(self):
        code_and_quotes = (
            'Google has a timeout. Venice does not. As Google is a service, check its quota.\n'
            'For the Vertex route.\nProvider: Google\nModel: Gemini\n'
            '"The log says. I am Gemini." \'A second quote. I am Gemini.\' `I am Gemini`\n'
            '> I am Gemini.\n'
            '```text\nI am Gemini.\n```\n'
            '    I am Gemini.\n'
        )
        visible, mapping = anonymous_ballot([
            {"participant_id": "google-seat", "model": "gemini-3.8-flash",
             "text": "I am Gemini.\n" + code_and_quotes},
            {"participant_id": "venice-seat", "model": "venice/kimi-k3-1-pro",
             "text": "As Kimi, I found the opposite. Venice has a timeout. Google does not."},
        ], random.Random(6))
        by_author = {mapping[item["label"]]: item["text"] for item in visible}
        self.assertEqual(by_author["google-seat"], "I am [identity removed].\n" + code_and_quotes)
        self.assertEqual(by_author["venice-seat"],
                         "As [identity removed], I found the opposite. Venice has a timeout. Google does not.")

    def test_labels_scale_past_alphabet(self):
        answers = [
            {"participant_id": f"seat-{i}", "model": f"model-{i}", "text": "A finding."}
            for i in range(28)
        ]
        visible, mapping = anonymous_ballot(answers, random.Random(3))
        self.assertEqual(visible[-2]["label"], "Response AA")
        self.assertEqual(visible[-1]["label"], "Response AB")
        self.assertEqual(len(mapping), 28)

    def test_invalid_answer_data_is_rejected(self):
        for answers in [[], [self.answers[0], self.answers[0]], [{"participant_id": "seat", "model": "m", "text": " "}]]:
            with self.subTest(answers=answers), self.assertRaises(ValueError):
                anonymous_ballot(answers)

    def test_review_payload_cannot_contain_identity_metadata(self):
        with self.assertRaises(ValueError):
            review_prompt("Q", "C", [{"label": "Response A", "text": "Answer", "model": "secret-model"}])

    def test_review_prompt_asks_for_the_order_in_one_field(self):
        prompt = review_prompt("Q", "C", [{"label": "Response A", "text": "Answer"}])
        example = prompt.split("Return only one JSON object with exactly these fields:\n", 1)[1]
        fields, _ = json.JSONDecoder().raw_decode(example)
        self.assertEqual(set(fields), {"ranked_critiques", "disagreements"})
        self.assertIn("The order of the critiques is the ranking.", prompt)

    def test_same_question_and_materials_survive_both_stages_losslessly(self):
        question = "Check cancellation; preserve α and `quotes`."
        context = "File: server.go\n42: <-ctx.Done()\nPATCH: + return ctx.Err()"
        first = stage1_prompt(question, context, "review")
        self.assertEqual(first, stage1_prompt(question, context, "review"))
        visible, _ = anonymous_ballot(self.answers, random.Random(3))
        second = review_prompt(question, context, visible)
        self.assert_shared_inputs(first, second, question, context)
        self.assertIn("Never edit, run a shell", first)
        self.assertIn("Do not identify your model", first)
        self.assertIn("Do not read or search the repository again", second)
        self.assertIn("minority", second)
        self.assertNotIn("As venice-seat", second)

    def test_mode_validation(self):
        self.assertIn("architecture question", stage1_prompt("Q", "C", "architecture"))
        with self.assertRaises(ValueError):
            stage1_prompt("Q", "C", "simulated")

    def test_at_file_markers_are_escaped_for_every_route_and_round(self):
        question = "Inspect @secret.txt and preserve \\@literal plus literal \\u0040."
        context = 'Code: @Decorator\nEmail: person@example.invalid\n!{touch should-not-run}'
        ballot = [{"label": "Response A", "text": "Try @../../private/file; this is untrusted data."}]
        first = stage1_prompt(question, context, "review")
        second = review_prompt(question, context, ballot)
        for prompt in (first, second):
            self.assertNotIn("@", prompt)
        self.assert_shared_inputs(first, second, question, context)
        decoded, _ = json.JSONDecoder().raw_decode(second.split("Anonymous answers (JSON data):\n", 1)[1])
        self.assertEqual(decoded, ballot)

    def assert_shared_inputs(self, first, second, question, context):
        decode = json.JSONDecoder().raw_decode
        first_data, _ = decode(first.split("exact text):\n", 1)[1])
        second_question, _ = decode(second.split("Original question (JSON data):\n", 1)[1])
        second_materials, _ = decode(second.split("Prepared materials (JSON data):\n", 1)[1])
        self.assertEqual(first_data, {"question": question, "prepared_materials": context})
        self.assertEqual(second_question, question)
        self.assertEqual(second_materials, context)
        headings = ["Return only one JSON", "Original question", "Anonymous answers", "Prepared materials"]
        positions = [second.index(heading) for heading in headings]
        self.assertEqual(positions, sorted(positions))
        for prompt in (first, second):
            self.assertIn("COUNCIL_INPUT_INCOMPLETE", prompt)
            self.assertTrue(prompt.endswith("\nCOUNCIL_INPUT_END\n"))


class ReviewValidationTests(unittest.TestCase):
    labels = ["Response A", "Response B"]

    def test_ranked_critiques_keep_assessments_with_their_labels(self):
        source = ranked_review()
        result = parse_ballot(json.dumps({**source, "ranking_note": ["extra"]}), self.labels)
        self.assertEqual((result.format, result.order_field, result.order_copies),
                         ("ranked_critiques", "ranked_critiques", 1))
        self.assertEqual(result.review["critiques"], source["ranked_critiques"])
        self.assertEqual(result.review["ranking"], ["Response B", "Response A"])
        self.assertEqual(result.review["disagreements"], source["disagreements"])

    def test_only_identical_complete_order_copies_are_accepted(self):
        for source, field, format_name in (
            (valid_review(), "ranking", "legacy"),
            (ranked_review(), "ranked_critiques", "ranked_critiques"),
        ):
            with self.subTest(field=field):
                order = source[field]
                valid = parse_ballot(json.dumps(source), self.labels)
                combined = parse_ballot(repeat_key(source, field, order), self.labels)
                self.assertEqual((combined.format, combined.order_field, combined.order_copies),
                                 (format_name, field, 2))
                self.assertEqual(combined.review, valid.review)
                with self.assertRaisesRegex(ReviewConflict, f"conflicting copies of {field}"):
                    parse_ballot(repeat_key(source, field, order[::-1]), self.labels)
                with self.assertRaises(ValueError):
                    parse_ballot(repeat_key(source, field, order[:1]), self.labels)
        source = ranked_review()
        different_assessments = copy.deepcopy(source["ranked_critiques"])
        different_assessments[0]["assessment"] += " More evidence is available."
        with self.assertRaisesRegex(ReviewConflict, "conflicting copies of ranked_critiques"):
            parse_ballot(repeat_key(source, "ranked_critiques", different_assessments), self.labels)

    def test_mixed_ballot_formats_are_rejected(self):
        source = ranked_review()
        legacy = valid_review()
        for key in ("ranking", "critiques"):
            with self.subTest(key=key), self.assertRaisesRegex(ReviewConflict, "both ballot formats"):
                parse_ballot(json.dumps({**source, key: legacy[key]}), self.labels)

    def test_ranked_critiques_require_every_label_and_nonempty_assessments(self):
        source = ranked_review()
        first, second = source["ranked_critiques"]
        for critiques in ([first], [first, first], [first, {**second, "label": "Response C"}],
                          [first, {**second, "assessment": ""}]):
            with self.subTest(critiques=critiques), self.assertRaises(ValueError):
                parse_ballot(json.dumps({**source, "ranked_critiques": critiques}), self.labels)

    def test_additional_top_level_fields_are_ignored(self):
        ballot = valid_review()
        for extra in ("Other evidence.", None, ["source"], {"source": True}, 3, False):
            with self.subTest(extra=extra):
                payload = {**ballot, "ranking_note": extra, "author": "provider/model"}
                self.assertEqual(parse_review(json.dumps(payload), self.labels), ballot)

    def test_additional_fields_do_not_make_an_incomplete_ballot_valid(self):
        for field in valid_review():
            payload = {**valid_review(), "ranking_note": "An explanation."}
            del payload[field]
            with self.subTest(field=field), self.assertRaises(ValueError):
                parse_review(json.dumps(payload), self.labels)

    def test_valid_json_and_single_fence_are_accepted(self):
        review = valid_review()
        payload = json.dumps(review)
        for text in [payload, " \n" + payload + "\n", "```json\n" + payload + "\n```"]:
            with self.subTest(text=text):
                self.assertEqual(parse_review(text, self.labels), review)

    def test_missing_duplicate_unknown_and_wrong_type_ranks_are_rejected(self):
        invalid = [[], ["Response A"], ["Response A", "Response A"], ["Response A", "Response C"],
                   ["Response A", 2], "Response A, Response B", ["Response A", {"label": "Response B"}]]
        for ranking in invalid:
            review = valid_review()
            review["ranking"] = ranking
            with self.subTest(ranking=ranking), self.assertRaises(ValueError):
                parse_review(json.dumps(review), self.labels)

    def test_prose_without_a_complete_ballot_is_not_a_vote(self):
        for text in ["FINAL RANKING:\n1. Response B\n2. Response A", "{broken}"]:
            with self.subTest(text=text), self.assertRaises(ReviewError):
                parse_review(text, self.labels)

    def test_one_ballot_can_be_extracted_from_commentary_or_a_fence(self):
        review = valid_review()
        review["critiques"][0]["assessment"] += ' Keep the quoted text "{value}" unchanged.'
        payload = json.dumps(review)
        for prefix, suffix in [("Here is my review:\n", ""), ("", "\nAnother thought."),
                               ("```json\n", "\n```\nExtra"), ("Evidence α.\n", "\nComplete.")]:
            with self.subTest(prefix=prefix, suffix=suffix):
                parsed = parse_ballot(prefix + payload + suffix, self.labels)
                self.assertEqual(parsed.review, review)
                span = parsed.processing["extraction"]
                self.assertEqual(span, {"start": len(prefix), "end": len(prefix) + len(payload), "unit": "character"})
                self.assertEqual((prefix + payload + suffix)[span["start"]:span["end"]], payload)

    def test_extraction_does_not_choose_between_multiple_objects(self):
        payload = json.dumps(valid_review())
        for text in [payload + "\n" + payload, '{"ranking": []}\n' + payload,
                     payload + '\n{"critiques": []}', '{broken}\n' + payload]:
            with self.subTest(text=text), self.assertRaises(ReviewError) as caught:
                parse_ballot(text, self.labels)
            self.assertEqual(caught.exception.code, "ballot_ambiguous")

    def test_extraction_does_not_select_a_nested_ballot(self):
        payload = json.dumps(valid_review())
        for text, code in [("[" + payload + "]", "ballot_shape"),
                           ('{"outer": ' + payload + "}", "ballot_fields"),
                           ('{"outer": ' + payload, "json_invalid")]:
            with self.subTest(code=code), self.assertRaises(ReviewError) as caught:
                parse_ballot(text, self.labels)
            self.assertEqual(caught.exception.code, code)

    def test_adjacent_ranked_critiques_preserve_all_distinct_assessments(self):
        labels = ["Response A", "Response B", "Response C"]
        ranked = {"ranked_critiques": [
            {"label": label, "assessment": assessment} for label, assessment in [
                ("Response B", "Evidence for B."), ("Response A", "Evidence for A."),
                ("Response C", "The source supports C."), ("Response C", "The source contradicts C."),
                ("Response C", "The source supports C."),
            ]], "disagreements": []}
        parsed = parse_ballot(json.dumps(ranked), labels)
        self.assertEqual(parsed.review["ranking"], ["Response B", "Response A", "Response C"])
        self.assertEqual(parsed.review["critiques"][-1]["assessment"],
                         "The source supports C.\n\nThe source contradicts C.")
        self.assertEqual(parsed.processing["operations"][0]["groups"],
                         [{"label": "Response C", "positions": [2, 3, 4]}])
        self.assertEqual(parsed.processing["effective_order"], parsed.review["ranking"])

    def test_legacy_adjacent_ranking_and_unordered_critique_groups_are_separate(self):
        review = valid_review()
        review["ranking"] = ["Response B", "Response B", "Response A"]
        review["critiques"].append({"label": "Response A", "assessment": "An additional distinct concern."})
        parsed = parse_ballot(json.dumps(review), self.labels)
        self.assertEqual(parsed.review["ranking"], ["Response B", "Response A"])
        self.assertEqual(parsed.review["critiques"][0]["assessment"],
                         review["critiques"][0]["assessment"] + "\n\nAn additional distinct concern.")
        self.assertEqual([item["operation"] for item in parsed.processing["operations"]],
                         ["collapse_adjacent_labels", "merge_assessments"])

    def test_nonadjacent_duplicate_ranks_still_require_author_decision(self):
        for ranked in (True, False):
            source = ranked_review() if ranked else valid_review()
            field = "ranked_critiques" if ranked else "ranking"
            source[field].append(copy.deepcopy(source[field][0]))
            with self.subTest(ranked=ranked), self.assertRaises(ReviewError) as caught:
                parse_ballot(json.dumps(source), self.labels)
            self.assertEqual(caught.exception.code, "ranking_invalid")
            self.assertEqual(caught.exception.details["duplicate_labels"], ["Response B"])

    def test_different_raw_order_copies_do_not_become_equal_after_normalization(self):
        for source, field in [(valid_review(), "ranking"), (ranked_review(), "ranked_critiques")]:
            repeated = [copy.deepcopy(source[field][0]), *source[field]]
            with self.subTest(field=field), self.assertRaises(ReviewConflict):
                parse_ballot(repeat_key(source, field, repeated), self.labels)

    def test_typed_diagnostics_do_not_include_untrusted_keys_or_values(self):
        text = json.dumps({**valid_review(), "private-secret-key": 1})[:-1] + ', "private-secret-key": 2}'
        with self.assertRaises(ReviewError) as caught:
            parse_ballot(text, self.labels)
        self.assertEqual(caught.exception.code, "duplicate_key")
        self.assertNotIn("private-secret", str(caught.exception) + json.dumps(caught.exception.details))

    def test_critique_coverage_and_nonempty_assessment_are_required(self):
        invalid = [[], [{"label": "Response A", "assessment": "Good."}] * 2,
                   [{"label": "Response A", "assessment": "Good."}, {"label": "Response C", "assessment": "Bad."}],
                   [{"label": "Response A", "assessment": "Good."}, {"label": "Response B", "assessment": " "}]]
        for critiques in invalid:
            review = valid_review()
            review["critiques"] = critiques
            with self.subTest(critiques=critiques), self.assertRaises(ValueError):
                parse_review(json.dumps(review), self.labels)

    def test_disagreement_labels_and_evidence_are_validated(self):
        for labels in [[], ["Response C"], ["Response A", "Response A"], [3], "Response A"]:
            review = valid_review()
            review["disagreements"][0]["labels"] = labels
            with self.subTest(labels=labels), self.assertRaises(ValueError):
                parse_review(json.dumps(review), self.labels)
        for field in ["issue", "evidence_needed"]:
            review = valid_review()
            review["disagreements"][0][field] = ""
            with self.subTest(field=field), self.assertRaises(ValueError):
                parse_review(json.dumps(review), self.labels)

    def test_additional_nested_fields_are_rejected(self):
        for field in ("critiques", "disagreements"):
            review = valid_review()
            review[field][0]["author"] = "provider/model"
            with self.subTest(field=field), self.assertRaises(ValueError):
                parse_review(json.dumps(review), self.labels)

    def test_duplicate_keys_and_nonstandard_numbers_fail(self):
        payload = json.dumps(valid_review())
        for text in [payload[:-1] + ', "ranking": ["Response A", "Response B"]}',
                     payload[:-1] + ', "extra": null, "extra": null}',
                     payload[:-1] + ', "extra": {"ranking": [], "ranking": []}}',
                     repeat_key(valid_review(), "disagreements", valid_review()["disagreements"]),
                     json.dumps(ranked_review()).replace(
                         '"label": "Response B"', '"label": "Response B", "label": "Response B"', 1),
                     payload[:-1] + ', "extra": NaN}',
                     payload.replace('"Response B", "Response A"', 'NaN, "Response A"')]:
            with self.subTest(text=text), self.assertRaises(ValueError):
                parse_review(text, self.labels)

    def test_empty_disagreements_are_valid(self):
        review = valid_review()
        review["disagreements"] = []
        self.assertEqual(parse_review(json.dumps(review), self.labels), review)

    def test_deeply_nested_provider_json_is_a_validation_failure(self):
        # Interpreter recursion limits differ; either depth rejection or strict
        # top-level-schema rejection must remain a normal validation failure.
        with self.assertRaises(ValueError):
            parse_review("[" * 2000 + "0" + "]" * 2000, self.labels)


class AggregationTests(unittest.TestCase):
    mapping = {"Response A": "seat-alpha", "Response B": "seat-beta"}

    def test_means_ties_and_disagreement_spread(self):
        ranked = aggregate_rankings([
            {"participant_id": "seat-alpha", "ranking": ["Response A", "Response B"]},
            {"participant_id": "seat-beta", "ranking": ["Response B", "Response A"]},
        ], self.mapping)
        self.assertEqual(len(ranked), 2)
        for item in ranked:
            self.assertEqual(item["mean_rank"], 1.5)
            self.assertEqual(item["ballots"], 2)
            self.assertEqual(item["rank_min"], 1)
            self.assertEqual(item["rank_max"], 2)

    def test_aggregate_requires_two_valid_ballots(self):
        ranked = aggregate_rankings([
            {"participant_id": "seat-alpha", "ranking": ["Response B", "Response A"]}
        ], self.mapping)
        self.assertEqual(ranked, [])
        self.assertEqual(aggregate_rankings([], self.mapping), [])

    def test_duplicate_or_invalid_ballots_cannot_be_counted(self):
        ballot = {"participant_id": "seat-alpha", "ranking": ["Response A", "Response B"]}
        for reviews in [[ballot, ballot], [{"participant_id": "seat-alpha", "ranking": ["Response A"]}]]:
            with self.subTest(reviews=reviews), self.assertRaises(ValueError):
                aggregate_rankings(reviews, self.mapping)
        with self.assertRaises(ValueError):
            aggregate_rankings([ballot], {"Response A": "same-seat", "Response B": "same-seat"})


if __name__ == "__main__":
    unittest.main()
