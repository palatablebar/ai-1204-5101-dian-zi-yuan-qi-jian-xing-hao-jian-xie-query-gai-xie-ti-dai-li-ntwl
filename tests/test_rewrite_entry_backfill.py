"""Regression tests for rewrite-entry intercept-recommendation backfill.

Covers the acceptance contract of the single-hop feedback stage wired into
``BomRewritePipeline.rewrite`` (the same entry served by the CLI ``rewrite``
subcommand and ``POST /api/v1/rewrite``):

* ticket recommendations return to the rewrite tree and the final ranking;
* backfill goes through the SAME M4 gate and M5 ranker (no parallel release);
* a recommendation that is itself blocked stays intercepted;
* original intercept tickets and audit records are never dropped;
* no multi-hop recommendation chain / graph re-expansion can revive banned parts;
* backfilled temp grade / voltage never fall below the query floor;
* ordering between backfill and original candidates follows the unified logit,
  with a reviewable per-candidate score breakdown and tree backfill report;
* same-edition deterministic replay still verifies.
"""

from __future__ import annotations

import io
import json
import tempfile
import threading
import unittest
import urllib.request
from contextlib import redirect_stdout
from pathlib import Path

from elec_bom_query import BomRewritePipeline, build_pipeline
from elec_bom_query.cli import main as cli_main
from elec_bom_query.core import WalRegistry
from elec_bom_query.rewrite_audit_log import AuditQueryFilter
from elec_bom_query.server import create_server

EVAL_TS = "2026-06-01T00:00:00Z"
SEED_EDITION_ID = "lex-2026-q1-base"


def edition_dict(
    edition_id: str,
    synonyms: list[dict] | None = None,
    eol_rules: list[dict] | None = None,
) -> dict:
    return {
        "edition_id": edition_id,
        "description": f"backfill test {edition_id}",
        "synonyms": synonyms or [],
        "eol_rules": eol_rules or [],
        "ranker_policy": {},
    }


class TestRecommendationBackfill(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.tmp = Path(self.tmpdir.name)

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def _custom_pipeline(self, edition: dict, policy: dict | None = None) -> BomRewritePipeline:
        db_path = self.tmp / f"{edition['edition_id']}.db"
        pipeline = BomRewritePipeline(WalRegistry(db_path), policy_data=policy or {})
        pipeline.releases.publish_from_dict(edition, expected_version=0)
        return pipeline

    def _seed_pipeline(self) -> BomRewritePipeline:
        return build_pipeline(db_path=self.tmp / "seed.db")

    # ------------------------------------------------------------------ core

    def test_seed_line_block_recommendation_returns_to_tree_and_ranking(self) -> None:
        """SN74LS* prefix line block: ticket rec SN74HCT00DR must reach tree + final rank."""
        pipe = self._seed_pipeline()
        resp = pipe.rewrite(
            "SN74LS00N 逻辑门 14pin",
            eval_time_utc=EVAL_TS,
            request_id="bf-seed-001",
        )

        tree_codes = [c.part_code for c in resp.rewrite_tree.candidates]
        self.assertIn("SN74LS00N", tree_codes)
        self.assertIn("SN74HCT00DR", tree_codes)

        bf = next(c for c in resp.rewrite_tree.candidates if c.part_code == "SN74HCT00DR")
        self.assertEqual(bf.relation, "INTERCEPT_RECOMMENDATION")
        self.assertEqual(bf.best_depth, 1)
        self.assertFalse(bf.is_direct_seed)
        self.assertEqual(bf.lineage_path, ("SN74LS00N", "SN74HCT00DR"))
        self.assertEqual(bf.temp_grade, "INDUSTRIAL")
        self.assertEqual(bf.voltage_v, 5.0)

        node = next(n for n in resp.rewrite_tree.tree_nodes if n.part_code == "SN74HCT00DR")
        self.assertEqual(node.parent_part, "SN74LS00N")
        self.assertEqual(node.relation, "INTERCEPT_RECOMMENDATION")

        # Final ranking is non-empty and the curated replacement is top.
        self.assertEqual(resp.ranking.decision.value, "ACCEPT")
        self.assertEqual(resp.ranking.top_candidate, "SN74HCT00DR")
        ranked_codes = [c.part_code for c in resp.ranking.candidates]
        self.assertEqual(ranked_codes, ["SN74HCT00DR"])
        self.assertAlmostEqual(
            sum(c.calibrated_probability for c in resp.ranking.candidates), 1.0, places=6
        )

        # Original intercept ticket survives verbatim with its recommendation.
        blocked = resp.compliance.blocked_tickets
        self.assertEqual([t.part_code for t in blocked], ["SN74LS00N"])
        self.assertEqual(blocked[0].rule_id, "ROHS-2026-002")
        self.assertEqual(blocked[0].recommended_replacement, "SN74HCT00DR")
        self.assertEqual(
            [c.candidate.part_code for c in resp.compliance.passed_candidates], ["SN74HCT00DR"]
        )
        self.assertEqual(resp.compliance.passed_candidates[0].decision.value, "ALLOW")

        # Reviewable report ties the injection to the originating ticket and rank.
        report = resp.rewrite_tree.backfill_report
        self.assertEqual(len(report), 1)
        entry = report[0]
        self.assertEqual(entry["recommendation"], "SN74HCT00DR")
        self.assertEqual(entry["state"], "INJECTED_RANKED")
        self.assertTrue(entry["injected"])
        self.assertEqual(entry["sources"][0]["rule_id"], "ROHS-2026-002")
        self.assertEqual(entry["sources"][0]["source_part"], "SN74LS00N")
        self.assertEqual(entry["spec_check"], "OK")
        self.assertEqual(entry["final_rank"], 1)
        ranked = resp.ranking.candidates[0]
        self.assertAlmostEqual(entry["raw_logit"], ranked.raw_logit, places=5)
        self.assertIn("terms", ranked.score_detail)

        # Audit ledger retains the original ticket and the augmented tree/ranking.
        records = pipe.audit.query(AuditQueryFilter(request_id="bf-seed-001"))
        self.assertEqual(len(records), 1)
        rec = records[0]
        self.assertEqual(rec.blocked_count, 1)
        self.assertEqual(rec.blocked_parts[0]["part_code"], "SN74LS00N")
        self.assertEqual(rec.blocked_parts[0]["recommended_replacement"], "SN74HCT00DR")
        self.assertEqual(rec.top_candidate, "SN74HCT00DR")
        self.assertEqual(rec.rewrite_tree["backfill_report"][0]["state"], "INJECTED_RANKED")

        # Same-edition deterministic replay reproduces the augmented output hash.
        replay = pipe.replay_edition(SEED_EDITION_ID, SEED_EDITION_ID, limit=10)
        self.assertTrue(replay.deterministic_verified)
        self.assertGreaterEqual(replay.exact_match_count, 1)

    def test_cli_rewrite_entry_emits_tree_tickets_and_ranking(self) -> None:
        """The CLI rewrite entry is the single deliverable surface for all three artifacts."""
        db_path = self.tmp / "cli.db"
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli_main(
                [
                    "rewrite",
                    "--query",
                    "SN74LS00N 逻辑门 14pin",
                    "--eval-time",
                    EVAL_TS,
                    "--db",
                    str(db_path),
                ]
            )
        self.assertEqual(rc, 0)
        payload = json.loads(buf.getvalue())
        self.assertEqual(payload["ranking"]["top_candidate"], "SN74HCT00DR")
        self.assertEqual(payload["ranking"]["decision"], "ACCEPT")
        self.assertIn("SN74HCT00DR", [c["part_code"] for c in payload["rewrite_tree"]["candidates"]])
        self.assertEqual(
            [t["part_code"] for t in payload["compliance"]["blocked_tickets"]], ["SN74LS00N"]
        )
        self.assertEqual(
            payload["rewrite_tree"]["backfill_report"][0]["state"], "INJECTED_RANKED"
        )
        self.assertTrue(Path(db_path).exists())

    def test_http_rewrite_endpoint_returns_backfilled_ranking(self) -> None:
        pipe = self._seed_pipeline()
        server = create_server("127.0.0.1", 0, pipe)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            body = json.dumps(
                {"query": "SN74LS00N 逻辑门 14pin", "eval_time_utc": EVAL_TS}
            ).encode("utf-8")
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/v1/rewrite",
                data=body,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(payload["ranking"]["top_candidate"], "SN74HCT00DR")
            self.assertIn(
                "SN74HCT00DR",
                [c["part_code"] for c in payload["rewrite_tree"]["candidates"]],
            )
            self.assertEqual(
                payload["rewrite_tree"]["backfill_report"][0]["state"], "INJECTED_RANKED"
            )
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    # ------------------------------------------------------------- safety

    def test_backfill_recommendation_that_is_still_blocked_is_intercepted(self) -> None:
        """A re-EOL/prohibited recommendation is re-checked by M4 and never reaches ranking."""
        edition = edition_dict(
            "ed-reblock",
            synonyms=[
                {
                    "source": "MIDRC01",
                    "target": "BANNEDL01",
                    "weight": 0.9,
                    "temp_grade": "AUTOMOTIVE_G1",
                    "voltage_v": 50.0,
                }
            ],
            eol_rules=[
                {
                    "rule_id": "R1",
                    "pattern": "OLDA01",
                    "match_type": "EXACT",
                    "status": "EOL",
                    "reason": "whole line discontinued",
                    "effective_from": "2026-01-01T00:00:00Z",
                    "recommended_replacement": "MIDRC01",
                },
                {
                    "rule_id": "R2",
                    "pattern": "MIDRC01",
                    "match_type": "EXACT",
                    "status": "PROHIBITED",
                    "reason": "recommended part itself banned",
                    "effective_from": "2026-01-01T00:00:00Z",
                    "recommended_replacement": "BANNEDL01",
                },
                {
                    "rule_id": "R3",
                    "pattern": "BANNEDL01",
                    "match_type": "EXACT",
                    "status": "PROHIBITED",
                    "reason": "chain leaf banned",
                    "effective_from": "2026-01-01T00:00:00Z",
                },
            ],
        )
        resp = self._custom_pipeline(edition).rewrite("OLDA01 逻辑门", eval_time_utc=EVAL_TS)

        # Original ticket first, then the ticket produced by re-checking the backfill.
        self.assertEqual(
            [(t.part_code, t.rule_id) for t in resp.compliance.blocked_tickets],
            [("OLDA01", "R1"), ("MIDRC01", "R2")],
        )
        original = resp.compliance.blocked_tickets[0]
        self.assertEqual(original.recommended_replacement, "MIDRC01")
        self.assertEqual(original.status.value, "EOL")

        # The re-blocked recommendation is absent from the final ranking.
        self.assertEqual([c.part_code for c in resp.ranking.candidates], [])
        self.assertEqual(resp.ranking.decision.value, "REJECT_OOD")

        # The attempted backfill is visible in the tree with its trace disposition.
        self.assertIn("MIDRC01", [c.part_code for c in resp.rewrite_tree.candidates])
        entry = resp.rewrite_tree.backfill_report[0]
        self.assertEqual(entry["recommendation"], "MIDRC01")
        self.assertEqual(entry["state"], "INJECTED_BLOCKED")
        self.assertTrue(any("BACKFILL_RE_BLOCKED:R2" in r for r in entry["reasons"]))

        # Multi-hop chain: neither the second recommendation nor graph neighbor enters.
        tree_codes = [c.part_code for c in resp.rewrite_tree.candidates]
        self.assertNotIn("BANNEDL01", tree_codes)
        self.assertNotIn("BANNEDL01", [t.part_code for t in resp.compliance.blocked_tickets])
        self.assertEqual(
            [n.part_code for n in resp.rewrite_tree.tree_nodes if n.relation == "INTERCEPT_RECOMMENDATION"],
            ["MIDRC01"],
        )

    def test_graph_edge_from_recommendation_is_not_traversed(self) -> None:
        """Backfill is one explicit hop: recommendation graph edges must not be expanded."""
        edition = edition_dict(
            "ed-nohop",
            synonyms=[
                # Edge hangs off the recommendation only; the query seed has no edge.
                {
                    "source": "NEWRC01",
                    "target": "BANNE02",
                    "weight": 0.95,
                    "temp_grade": "INDUSTRIAL",
                    "voltage_v": 32.0,
                }
            ],
            eol_rules=[
                {
                    "rule_id": "R1",
                    "pattern": "OLDB01",
                    "match_type": "EXACT",
                    "status": "EOL",
                    "effective_from": "2026-01-01T00:00:00Z",
                    "recommended_replacement": "NEWRC01",
                },
                {
                    "rule_id": "R2",
                    "pattern": "BANNE02",
                    "match_type": "EXACT",
                    "status": "PROHIBITED",
                    "effective_from": "2026-01-01T00:00:00Z",
                },
            ],
        )
        resp = self._custom_pipeline(edition).rewrite("OLDB01 逻辑门", eval_time_utc=EVAL_TS)
        codes = [c.part_code for c in resp.rewrite_tree.candidates]
        self.assertIn("NEWRC01", codes)
        self.assertNotIn("BANNE02", codes)
        self.assertEqual(resp.ranking.top_candidate, "NEWRC01")
        self.assertEqual([t.part_code for t in resp.compliance.blocked_tickets], ["OLDB01"])

    # ------------------------------------------------------------- spec floor

    def test_spec_floor_suppresses_lower_temp_and_voltage_rule_rated_rec(self) -> None:
        edition = edition_dict(
            "ed-floor-rule",
            eol_rules=[
                {
                    "rule_id": "R1",
                    "pattern": "OLDCAP01",
                    "match_type": "EXACT",
                    "status": "EOL",
                    "effective_from": "2026-01-01T00:00:00Z",
                    "recommended_replacement": "LOWREC01",
                    "replacement_temp_grade": "COMMERCIAL",
                    "replacement_voltage_v": 25.0,
                }
            ],
        )
        resp = self._custom_pipeline(edition).rewrite(
            "OLDCAP01 0805 100nF 50V X7R -40~125℃", eval_time_utc=EVAL_TS
        )
        self.assertNotIn("LOWREC01", [c.part_code for c in resp.rewrite_tree.candidates])
        entry = resp.rewrite_tree.backfill_report[0]
        self.assertEqual(entry["state"], "SUPPRESSED_SPEC_FLOOR")
        self.assertEqual(entry["spec_check"], "FAILED")
        self.assertFalse(entry["injected"])
        self.assertTrue(any("TEMP_GRADE_COMMERCIAL_BELOW_QUERY_AUTOMOTIVE_G1" in r for r in entry["reasons"]))
        self.assertTrue(any("VOLTAGE_25V_BELOW_QUERY_50V" in r for r in entry["reasons"]))
        # Original intercept record remains and the query ends with no compliant candidate.
        self.assertEqual([t.part_code for t in resp.compliance.blocked_tickets], ["OLDCAP01"])
        self.assertEqual(resp.ranking.decision.value, "REJECT_OOD")
        self.assertEqual(resp.ranking.candidates, tuple())

    def test_spec_floor_uses_graph_rating_and_accepts_equal_ratings(self) -> None:
        edition = edition_dict(
            "ed-floor-graph",
            synonyms=[
                {
                    "source": "SPECX1",
                    "target": "GRAPHOK01",
                    "weight": 0.9,
                    "package": "0805",
                    "temp_grade": "INDUSTRIAL",
                    "voltage_v": 50.0,
                    "dielectric": "X7R",
                },
                {
                    "source": "SPECX2",
                    "target": "GRAPHLOW1",
                    "weight": 0.9,
                    "package": "0805",
                    "temp_grade": "COMMERCIAL",
                    "voltage_v": 25.0,
                    "dielectric": "Y5V",
                },
            ],
            eol_rules=[
                {
                    "rule_id": "R1",
                    "pattern": "OLDOK01",
                    "match_type": "EXACT",
                    "status": "EOL",
                    "effective_from": "2026-01-01T00:00:00Z",
                    "recommended_replacement": "GRAPHOK01",
                },
                {
                    "rule_id": "R2",
                    "pattern": "OLDLOW1",
                    "match_type": "EXACT",
                    "status": "EOL",
                    "effective_from": "2026-01-01T00:00:00Z",
                    "recommended_replacement": "GRAPHLOW1",
                },
            ],
        )
        pipe = self._custom_pipeline(edition)

        # Boundary equality: INDUSTRIAL >= INDUSTRIAL and 50V >= 50V passes.
        ok = pipe.rewrite(
            "OLDOK01 0805 100nF 50V X7R -40~85℃", eval_time_utc=EVAL_TS
        )
        entry_ok = ok.rewrite_tree.backfill_report[0]
        self.assertEqual(entry_ok["rating_source"], "GRAPH")
        self.assertEqual(entry_ok["state"], "INJECTED_RANKED")
        self.assertEqual(ok.ranking.top_candidate, "GRAPHOK01")

        # Graph-derived downgrade is suppressed.
        low = pipe.rewrite(
            "OLDLOW1 0805 100nF 50V X7R -40~85℃", eval_time_utc=EVAL_TS
        )
        entry_low = low.rewrite_tree.backfill_report[0]
        self.assertEqual(entry_low["state"], "SUPPRESSED_SPEC_FLOOR")
        self.assertIn("TEMP_GRADE_COMMERCIAL_BELOW_QUERY_INDUSTRIAL", entry_low["reasons"][0])
        self.assertNotIn("GRAPHLOW1", [c.part_code for c in low.rewrite_tree.candidates])

    # ------------------------------------------------------------- ordering

    def test_backfill_and_original_candidates_share_unified_logit_order(self) -> None:
        edition = edition_dict(
            "ed-order",
            synonyms=[
                {
                    "source": "MIXDA1",
                    "target": "GOODOR1",
                    "weight": 0.95,
                    "package": "SOIC-8",
                    "temp_grade": "INDUSTRIAL",
                    "voltage_v": 32.0,
                }
            ],
            eol_rules=[
                {
                    "rule_id": "R1",
                    "pattern": "MIXDA1",
                    "match_type": "EXACT",
                    "status": "EOL",
                    "effective_from": "2026-01-01T00:00:00Z",
                    "recommended_replacement": "BFBACK1",
                    "replacement_temp_grade": "AUTOMOTIVE_G1",
                    "replacement_voltage_v": 32.0,
                }
            ],
        )
        resp = self._custom_pipeline(edition).rewrite("MIXDA1 SOIC8 -40~125℃", eval_time_utc=EVAL_TS)

        ranked = resp.ranking.candidates
        self.assertEqual({c.part_code for c in ranked}, {"GOODOR1", "BFBACK1"})
        logits = [c.raw_logit for c in ranked]
        self.assertEqual(logits, sorted(logits, reverse=True), "rank order must follow the shared logit")
        self.assertEqual(ranked[0].part_code, "BFBACK1")
        self.assertTrue(ranked[0].temp_grade_compatible)
        self.assertFalse(ranked[1].temp_grade_compatible)
        # Both candidates expose the same score breakdown contract.
        for candidate in ranked:
            self.assertIn("terms", candidate.score_detail)
            self.assertIn("path_weight", candidate.score_detail["terms"])
        report_by_code = {e["recommendation"]: e for e in resp.rewrite_tree.backfill_report}
        bf_entry = report_by_code["BFBACK1"]
        self.assertEqual(bf_entry["state"], "INJECTED_RANKED")
        self.assertEqual(bf_entry["final_rank"], 1)
        self.assertAlmostEqual(bf_entry["raw_logit"], ranked[0].raw_logit, places=5)
        # Probabilities are the single calibrated softmax over the merged set.
        self.assertAlmostEqual(sum(c.calibrated_probability for c in ranked), 1.0, places=6)

    def test_disabling_backfill_keeps_legacy_empty_terminal_rank(self) -> None:
        edition = edition_dict(
            "ed-disabled",
            eol_rules=[
                {
                    "rule_id": "R1",
                    "pattern": "OLDA01",
                    "match_type": "EXACT",
                    "status": "EOL",
                    "effective_from": "2026-01-01T00:00:00Z",
                    "recommended_replacement": "MIDRC01",
                }
            ],
        )
        pipe = self._custom_pipeline(edition, policy={"replacement_backfill": {"enabled": False}})
        resp = pipe.rewrite("OLDA01 逻辑门", eval_time_utc=EVAL_TS)
        self.assertEqual([c.part_code for c in resp.rewrite_tree.candidates], ["OLDA01"])
        self.assertEqual(resp.rewrite_tree.backfill_report, ())
        self.assertEqual(resp.ranking.candidates, tuple())
        self.assertEqual(resp.ranking.decision.value, "REJECT_OOD")
        self.assertEqual([t.part_code for t in resp.compliance.blocked_tickets], ["OLDA01"])

    def test_backfill_output_is_deterministic_across_repeated_runs(self) -> None:
        edition = edition_dict(
            "ed-det",
            eol_rules=[
                {
                    "rule_id": "R1",
                    "pattern": "OLDA01",
                    "match_type": "EXACT",
                    "status": "EOL",
                    "effective_from": "2026-01-01T00:00:00Z",
                    "recommended_replacement": "MIDRC01",
                    "replacement_temp_grade": "INDUSTRIAL",
                    "replacement_voltage_v": 5.0,
                }
            ],
        )
        pipe = self._custom_pipeline(edition)
        first = pipe.rewrite("OLDA01 逻辑门", eval_time_utc=EVAL_TS, request_id="det-1")
        second = pipe.rewrite("OLDA01 逻辑门", eval_time_utc=EVAL_TS, request_id="det-2")
        self.assertEqual(
            [c.to_dict() for c in first.ranking.candidates],
            [c.to_dict() for c in second.ranking.candidates],
        )
        self.assertEqual(
            [t.to_dict() for t in first.compliance.blocked_tickets],
            [t.to_dict() for t in second.compliance.blocked_tickets],
        )
        self.assertEqual(
            [dict(e) for e in first.rewrite_tree.backfill_report],
            [dict(e) for e in second.rewrite_tree.backfill_report],
        )
        replay = pipe.replay_edition("ed-det", "ed-det", limit=10)
        self.assertTrue(replay.deterministic_verified)
        self.assertEqual(replay.exact_match_count, 2)


if __name__ == "__main__":
    unittest.main()
