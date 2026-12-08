from __future__ import annotations

import copy
import hashlib
import json
import os
import tempfile
import unittest
import threading
import urllib.request
import urllib.error
from pathlib import Path
from unittest.mock import patch

from transform_agent.adapters import (
    ExternalModelAdapter,
    FallbackAdapter,
    ProviderUnavailableError,
    customer_reference_transform,
)
from transform_agent.demo import DEFAULT_SKILL_PATH, load_skill
from transform_agent.metrics import measure_development
from transform_agent.dsl import (
    MAX_INPUT_BYTES,
    PreparedSkill,
    TransformError,
    UnsupportedOperationError,
    transform,
)
from transform_agent.evaluation import evaluate_acceptance
from transform_agent.evaluation import AcceptanceIsolationError, load_sealed_acceptance
from transform_agent.registry import EpisodeLog, PromotionRejected, SkillRegistry
from transform_agent.router import TransformRouter
from transform_agent.synthesis import synthesize_skill
from transform_agent.benchmark import benchmark_batch, http_load_test
from transform_agent.local_model import LocalGemmaAdapter, LocalModelUnavailableError
from transform_agent.health import FallbackWatchdog
from transform_agent.storage import ProductionStore
from transform_agent.server import serve


def input_record(*, status: str = "active", amount: str = "12.5") -> str:
    return json.dumps(
        [
            {
                "id": "C-1",
                "full_name": " Ada Lovelace ",
                "email": "ADA@example.test",
                "joined": "2025-01-02",
                "amount": amount,
                "state": status,
            }
        ]
    )


def promotion_metrics(**overrides: float) -> dict[str, float]:
    metrics = {
        "candidate_quality": 1.0,
        "baseline_quality": 1.0,
        "candidate_latency_ms": 9.0,
        "baseline_latency_ms": 10.0,
    }
    metrics.update(overrides)
    return metrics


class TransformTests(unittest.TestCase):
    def setUp(self) -> None:
        self.skill = load_skill()

    def test_normalizes_json_and_csv(self) -> None:
        json_output = transform(input_record(), "json", self.skill)
        csv_input = (
            "id,full_name,email,joined,amount,state\n"
            "C-2,Grace Hopper,grace@example.test,01/03/2025,0,new\n"
        )
        csv_output = transform(csv_input, "csv", self.skill)
        self.assertEqual(json_output[0]["name"], "Ada Lovelace")
        self.assertEqual(json_output[0]["amount"], 12.5)
        self.assertEqual(csv_output[0]["signup_date"], "2025-01-03")

    def test_prepared_skill_reuses_validated_snapshot(self) -> None:
        prepared = PreparedSkill(self.skill)
        expected = transform(input_record(), "json", self.skill)
        self.skill["operations"][0]["to"] = "changed"
        self.assertEqual(prepared.transform(input_record(), "json"), expected)

    def test_prepared_skill_cache_is_bounded_and_copies_results(self) -> None:
        prepared = PreparedSkill(self.skill)
        first = prepared.transform(input_record(), "json")
        second = prepared.transform(input_record(), "json")
        first[0]["name"] = "mutated"
        self.assertEqual(second[0]["name"], "Ada Lovelace")
        self.assertLessEqual(len(prepared._record_cache), prepared._record_cache_limit)

    def test_rejects_malformed_and_oversized_input(self) -> None:
        with self.assertRaises(TransformError):
            transform('{"not":"an array"}', "json", self.skill)
        with self.assertRaises(TransformError):
            transform(
                '[{"id":"C-1","id":"C-2","full_name":"a","email":"a@b.test","joined":"2025-01-01","amount":"1","state":"new"}]',
                "json",
                self.skill,
            )
        with self.assertRaises(TransformError):
            transform(" " * (MAX_INPUT_BYTES + 1), "json", self.skill)
        with self.assertRaises(TransformError):
            transform(input_record(amount="not-a-number"), "json", self.skill)
        with self.assertRaises(TransformError):
            transform(input_record(amount="1000001"), "json", self.skill)
        with self.assertRaises(TransformError):
            transform(input_record(amount="true"), "json", self.skill)
        with self.assertRaises(TransformError):
            transform(
                "id,id,full_name,email,joined,amount,state\nC-1,C-2,A,a@b.test,2025-01-01,1,new\n",
                "csv",
                self.skill,
            )

    def test_rejects_input_outside_contract_and_unknown_operations(self) -> None:
        extra_field = json.loads(input_record())
        extra_field[0]["uncontracted"] = "value"
        with self.assertRaises(TransformError):
            transform(json.dumps(extra_field), "json", self.skill)
        broken = copy.deepcopy(self.skill)
        broken["operations"].append({"op": "run_code", "source": "not executed"})
        with self.assertRaises(UnsupportedOperationError):
            transform(input_record(), "json", broken)


class SynthesisTests(unittest.TestCase):
    def test_synthesizes_verified_skill_from_paired_records(self) -> None:
        examples = [
            {
                "input": [
                    {
                        "id": "C-1",
                        "full_name": " Ada   Lovelace ",
                        "email": "ADA@EXAMPLE.TEST",
                        "joined": "2025-01-02",
                        "amount": "12.50",
                        "state": "ACTIVE",
                    },
                    {
                        "id": "C-2",
                        "full_name": "Grace Hopper",
                        "email": "GRACE@EXAMPLE.TEST",
                        "joined": "01/03/2025",
                        "amount": "0",
                        "state": "new",
                    },
                ],
                "expected": [
                    {
                        "customer_id": "C-1",
                        "name": "Ada Lovelace",
                        "email": "ada@example.test",
                        "signup_date": "2025-01-02",
                        "amount": 12.5,
                        "status": "active",
                    },
                    {
                        "customer_id": "C-2",
                        "name": "Grace Hopper",
                        "email": "grace@example.test",
                        "signup_date": "2025-01-03",
                        "amount": 0.0,
                        "status": "new",
                    },
                ],
            },
            {
                "input": [
                    {
                        "id": "C-3",
                        "full_name": "Katherine Johnson",
                        "email": "KJ@EXAMPLE.TEST",
                        "joined": "2025/02/04",
                        "amount": "20",
                        "state": "qualified",
                    },
                    {
                        "id": "C-4",
                        "full_name": "  Dorothy Vaughan ",
                        "email": "DV@EXAMPLE.TEST",
                        "joined": "02/05/2025",
                        "amount": "8",
                        "state": "inactive",
                    },
                ],
                "expected": [
                    {
                        "customer_id": "C-3",
                        "name": "Katherine Johnson",
                        "email": "kj@example.test",
                        "signup_date": "2025-02-04",
                        "amount": 20.0,
                        "status": "qualified",
                    },
                    {
                        "customer_id": "C-4",
                        "name": "Dorothy Vaughan",
                        "email": "dv@example.test",
                        "signup_date": "2025-02-05",
                        "amount": 8.0,
                        "status": "inactive",
                    },
                ],
            },
        ]
        skill = synthesize_skill(examples, skill_id="customers", version="1.0.0")
        for pair in examples:
            output = transform(json.dumps(pair["input"]), "json", skill)
            self.assertEqual(output, pair["expected"])

    def test_rejects_insufficient_or_ambiguous_pairs(self) -> None:
        with self.assertRaises(TransformError):
            synthesize_skill([], skill_id="test", version="1")
        ambiguous = [
            {"input": [{"left": "x", "right": "x"}], "expected": [{"value": "y"}]},
            {"input": [{"left": "a", "right": "a"}], "expected": [{"value": "b"}]},
        ]
        with self.assertRaises(TransformError):
            synthesize_skill(ambiguous, skill_id="test", version="1")

    def test_synthesizes_explicit_mapping_only_after_other_fields_match(self) -> None:
        examples = [
            {
                "input": [{"id": "1", "code": " A "}, {"id": "2", "code": "B"}],
                "expected": [{"id": "1", "label": "alpha"}, {"id": "2", "label": "beta"}],
            },
            {
                "input": [{"id": "3", "code": "a"}, {"id": "4", "code": " C "}],
                "expected": [{"id": "3", "label": "alpha"}, {"id": "4", "label": "gamma"}],
            },
        ]
        skill = synthesize_skill(examples, skill_id="labels", version="1.0")
        self.assertIn("mapping", [operation["op"] for operation in skill["operations"]])
        self.assertEqual(
            transform(json.dumps(examples[1]["input"]), "json", skill),
            examples[1]["expected"],
        )


class RegistryAndRoutingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.skill = load_skill()
        self.registry = SkillRegistry()

    def _promote(self, skill: dict, metrics: dict[str, float] | None = None) -> None:
        self.registry.add_candidate(skill)
        self.registry.promote(
            skill["id"], skill["version"], metrics or promotion_metrics()
        )

    def test_promotion_requires_tests_quality_and_measured_benefit(self) -> None:
        self.registry.add_candidate(self.skill)
        with self.assertRaises(PromotionRejected):
            self.registry.promote(
                self.skill["id"],
                self.skill["version"],
                promotion_metrics(candidate_quality=0.8),
            )
        with self.assertRaises(PromotionRejected):
            self.registry.promote(
                self.skill["id"],
                self.skill["version"],
                promotion_metrics(candidate_latency_ms=10.0),
            )
        self.registry.promote(
            self.skill["id"], self.skill["version"], promotion_metrics()
        )
        self.assertEqual(
            self.registry.get_version(self.skill["id"], self.skill["version"])["state"],
            "active",
        )

    def test_promotion_accepts_cache_benefit(self) -> None:
        self.registry.add_candidate(self.skill)
        metrics = promotion_metrics(
            candidate_latency_ms=1.0,
            baseline_latency_ms=2.0,
        )
        self.registry.promote(
            self.skill["id"], self.skill["version"], metrics
        )
        self.assertEqual(
            self.registry.get_active(self.skill["id"])["version"],
            self.skill["version"],
        )

    def test_successful_skill_routes_and_failed_skill_uses_fallback(self) -> None:
        skill = copy.deepcopy(self.skill)
        for operation in skill["operations"]:
            if operation["op"] == "mapping":
                operation["values"].pop("inactive")
        self._promote(skill)
        router = TransformRouter(
            self.registry, FallbackAdapter(customer_reference_transform)
        )
        result = router.route(
            input_record(), "json", skill_id=skill["id"], task_id="test", synthetic=True
        )
        self.assertEqual(result.route, "skill")
        fallback = router.route(
            input_record(status="inactive"),
            "json",
            skill_id=skill["id"],
            task_id="fallback-test",
            synthetic=True,
        )
        self.assertEqual(fallback.route, "fallback")
        self.assertIn("no mapping", fallback.fallback_reason)
        self.assertEqual(fallback.output[0]["status"], "inactive")

    def test_rollback_restores_previous_active_version(self) -> None:
        first = copy.deepcopy(self.skill)
        self._promote(first)
        second = copy.deepcopy(self.skill)
        second["version"] = "1.1.0"
        self._promote(second)
        self.registry.rollback(first["id"], first["version"])
        self.assertEqual(
            self.registry.get_active(first["id"])["version"], first["version"]
        )
        self.assertEqual(
            self.registry.get_version(first["id"], second["version"])["state"],
            "rolled_back",
        )

    def test_candidate_cannot_bypass_promotion_by_rolling_back(self) -> None:
        self.registry.add_candidate(self.skill)
        with self.assertRaises(ValueError):
            self.registry.rollback(self.skill["id"], self.skill["version"])

    def test_development_metrics_are_computed_from_dev_cases(self) -> None:
        metrics = measure_development(
            self.skill, customer_reference_transform, repetitions=2
        )
        self.assertEqual(metrics["candidate_quality"], 1.0)
        self.assertEqual(metrics["baseline_quality"], 1.0)
        self.assertGreater(metrics["candidate_latency_ms"], 0)
        self.assertGreater(metrics["baseline_latency_ms"], 0)

    def test_quarantine_removes_active_version(self) -> None:
        self._promote(self.skill)
        self.registry.quarantine(self.skill["id"], self.skill["version"])
        self.assertIsNone(self.registry.get_active(self.skill["id"]))

    def test_episode_log_keeps_metadata_not_payload(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "episodes.jsonl"
            EpisodeLog(path).record(
                task_id="synthetic", source_format="json", payload=input_record(),
                route="fallback", outcome="success", synthetic=True
            )
            text = path.read_text(encoding="utf-8")
            self.assertNotIn("Ada Lovelace", text)
            self.assertIn("input_sha256", text)

    def test_registry_persists_versions(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "registry.json"
            registry = SkillRegistry(path)
            registry.add_candidate(self.skill)
            reloaded = SkillRegistry(path)
            self.assertEqual(
                reloaded.get_version(self.skill["id"], self.skill["version"])["state"],
                "candidate",
            )

    def test_acceptance_is_read_only_and_returns_aggregate(self) -> None:
        case = self.skill["development_cases"][0]
        result = evaluate_acceptance(
            self.skill,
            [{"input": case["input"], "format": case["format"], "expected": case["expected"]}],
        )
        self.assertEqual(result["passed"], 1)
        self.assertEqual(self.registry._data["versions"], {})

    def test_acceptance_loader_requires_external_immutable_sha_manifest(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cases = root / "cases.json"
            manifest = root / "manifest.json"
            raw = json.dumps([{"input": "[]", "format": "json", "expected": []}]).encode()
            cases.write_bytes(raw)
            manifest.write_text(
                json.dumps(
                    {
                        "immutable": True,
                        "feedback_allowed": False,
                        "sha256": hashlib.sha256(raw).hexdigest(),
                    }
                ),
                encoding="utf-8",
            )
            loaded = load_sealed_acceptance(cases, manifest)
            self.assertEqual(len(loaded), 1)

            cases.write_text("[]", encoding="utf-8")
            with self.assertRaises(AcceptanceIsolationError):
                load_sealed_acceptance(cases, manifest)

    def test_acceptance_loader_rejects_repository_files(self) -> None:
        in_repo = Path("examples/pairs.synthetic.json")
        manifest = Path("/tmp/acceptance-manifest.json")
        with self.assertRaises(AcceptanceIsolationError):
            load_sealed_acceptance(in_repo, manifest)

    def test_external_adapter_is_disabled_budgeted_and_synthetic_only(self) -> None:
        disabled = ExternalModelAdapter()
        with self.assertRaises(ProviderUnavailableError):
            disabled.complete("synthetic prompt", synthetic_only=True, estimated_cost=0)
        enabled = ExternalModelAdapter(enabled=True, budget_limit=0.1)
        with self.assertRaises(ProviderUnavailableError):
            enabled.complete("request", synthetic_only=False, estimated_cost=0.01)
        with self.assertRaises(ProviderUnavailableError):
            enabled.complete("request", synthetic_only=True, estimated_cost=0.2)
        with self.assertRaises(ProviderUnavailableError):
            enabled.complete("request", synthetic_only=True, estimated_cost=0.01)


class BenchmarkAndLocalModelTests(unittest.TestCase):
    def test_http_load_test_rejects_external_urls(self) -> None:
        with self.assertRaises(ValueError):
            http_load_test(
                url="https://example.com",
                token="x" * 32,
                skill_id="customer-normalizer",
                requests=1,
                concurrency=1,
            )
    def test_benchmark_returns_multiple_metrics_for_one_batch(self) -> None:
        with patch.dict(os.environ, {"TRANSFORM_AGENT_COMMIT": "cb247d3e708e9ada0c20d41cb3b54439ccd8c35c"}):
            result = benchmark_batch(record_count=10, repetitions=2, rounds=3)
        self.assertEqual(result["record_count"], 10)
        self.assertEqual(result["benchmark_version"], "1")
        self.assertIn("platform", result["environment"])
        self.assertIn("python", result["environment"])
        self.assertIn("git_commit", result["environment"])
        self.assertEqual(
            result["environment"]["git_commit"],
            "cb247d3e708e9ada0c20d41cb3b54439ccd8c35c",
        )
        self.assertEqual(result["candidate_quality"], 1.0)
        self.assertGreater(result["candidate_median_ms"], 0)
        self.assertGreater(result["baseline_median_ms"], 0)

    def test_gemma_adapter_never_downloads_or_loads_a_model(self) -> None:
        disabled = LocalGemmaAdapter()
        with self.assertRaises(LocalModelUnavailableError):
            disabled.complete("synthetic", synthetic_only=True)
        enabled = LocalGemmaAdapter(
            enabled=True,
            model_path="/tmp/not-present-gemma.gguf",
            budget_bytes=1024,
        )
        with self.assertRaises(LocalModelUnavailableError):
            enabled.complete("synthetic", synthetic_only=True)
        with tempfile.TemporaryDirectory() as directory:
            model = Path(directory) / "gemma.gguf"
            model.write_bytes(b"x")
            enabled = LocalGemmaAdapter(
                enabled=True,
                model_path=model,
                budget_bytes=1024,
            )
            with self.assertRaises(LocalModelUnavailableError):
                enabled.complete("synthetic", synthetic_only=True)


class ProductionTests(unittest.TestCase):
    def test_production_store_persists_active_skill_and_episode(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = ProductionStore(Path(directory) / "production.sqlite")
            skill = load_skill()
            store.add_candidate(skill)
            store.activate(skill["id"], skill["version"], {"candidate_quality": 1.0})
            self.assertEqual(store.get_active(skill["id"])["version"], skill["version"])
            store.record_episode(
                timestamp="2026-12-08T00:00:00Z",
                task_id="test",
                source_format="json",
                input_sha256="a" * 64,
                route="skill",
                outcome="success",
                synthetic=True,
            )
            counts = store.episode_counts()
            self.assertEqual(counts["routes"]["skill"], 1)
            store.quarantine(skill["id"], skill["version"])
            self.assertIsNone(store.get_active(skill["id"]))
            store.close()

    def test_watchdog_quarantines_after_fallback_rate(self) -> None:
        quarantined = []
        watchdog = FallbackWatchdog(
            lambda skill_id, version: quarantined.append((skill_id, version)),
            window_size=10,
            fallback_limit=0.05,
        )
        activated = False
        for index in range(10):
            activated = watchdog.observe(
                skill_id="customer-normalizer",
                version="1.0.0",
                used_fallback=index < 6,
            )
        self.assertTrue(activated)
        self.assertEqual(
            quarantined,
            [("customer-normalizer", "1.0.0")],
        )

    def test_router_integrates_fallback_watchdog(self) -> None:
        skill = load_skill()
        registry = SkillRegistry()
        registry.add_candidate(skill)
        registry.promote(
            skill["id"],
            skill["version"],
            {
                "candidate_quality": 1.0,
                "baseline_quality": 1.0,
                "candidate_latency_ms": 1.0,
                "baseline_latency_ms": 2.0,
            },
        )
        quarantined = []
        watchdog = FallbackWatchdog(
            lambda skill_id, version: (
                registry.quarantine(skill_id, version),
                quarantined.append((skill_id, version)),
            ),
            window_size=10,
            fallback_limit=0.05,
        )
        router = TransformRouter(
            registry,
            FallbackAdapter(customer_reference_transform),
            fallback_watchdog=watchdog,
        )
        # The fallback is triggered by contract/skill execution errors.
        payload = json.loads(input_record())
        payload[0]["outside_contract"] = "value"
        payload = json.dumps(payload)
        for _ in range(10):
            try:
                router.route(
                    payload,
                    "json",
                    skill_id=skill["id"],
                    task_id="watchdog-test",
                    synthetic=True,
                )
            except TransformError:
                pass
        self.assertEqual(
            quarantined,
            [("customer-normalizer", "1.0.0")],
        )

    def test_health_and_authenticated_synthetic_http_server(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            registry_path = Path(directory) / "registry.json"
            episodes_path = Path(directory) / "episodes.jsonl"
            registry = SkillRegistry(registry_path)
            skill = load_skill()
            registry.add_candidate(skill)
            registry.promote(
                skill["id"],
                skill["version"],
                {
                    "candidate_quality": 1.0,
                    "baseline_quality": 1.0,
                    "candidate_latency_ms": 1.0,
                    "baseline_latency_ms": 2.0,
                },
            )
            router = TransformRouter(
                registry,
                FallbackAdapter(customer_reference_transform),
                EpisodeLog(episodes_path),
            )
            token = "x" * 32
            server = __import__(
                "transform_agent.server",
                fromlist=["make_handler"],
            ).make_handler
            http_server = __import__(
                "transform_agent.server",
                fromlist=["TransformServer"],
            ).TransformServer(("127.0.0.1", 0), server(router, token))
            thread = threading.Thread(target=http_server.serve_forever)
            thread.daemon = True
            thread.start()
            base = f"http://127.0.0.1:{http_server.server_address[1]}"
            try:
                with urllib.request.urlopen(base + "/health", timeout=2) as response:
                    health = json.loads(response.read())
                self.assertEqual(health["status"], "ok")
                request = urllib.request.Request(
                    base + "/transform",
                    data=json.dumps(
                        {
                            "payload": input_record(),
                            "format": "json",
                            "skill_id": skill["id"],
                            "task_id": "http-test",
                        }
                    ).encode(),
                    headers={
                        "Authorization": "Bearer " + token,
                        "X-Synthetic-Only": "true",
                        "Content-Type": "application/json",
                    },
                    method="POST",
                )
                with urllib.request.urlopen(request, timeout=2) as response:
                    result = json.loads(response.read())
                self.assertEqual(result["route"], "skill")
                load = http_load_test(
                    url=base,
                    token=token,
                    skill_id=skill["id"],
                    requests=5,
                    concurrency=2,
                )
                self.assertEqual(load["successful"], 5)
                self.assertEqual(load["failures"], 0)
            finally:
                http_server.shutdown()
                http_server.server_close()
                thread.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
