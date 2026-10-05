from __future__ import annotations

import importlib.util
import inspect
import os
import subprocess
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

import harness_core
import project_workspace
from code_search import engine


class SearchRefreshDeferralTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.paths = harness_core.HarnessPaths(self.root, self.root / "global")
        self.addCleanup(mock.patch.stopall)
        mock.patch.dict(os.environ, {"AWOKI_DISABLE_QDRANT": "1", "AWOKI_RERANK_ENABLED": "0"}).start()
        self.start = mock.patch.object(
            harness_core.code_index_jobs, "start",
            return_value={"status": "started", "job": {"job_id": "fixture-index-job"}},
        ).start()
        harness_core.project_create("demo", paths=self.paths)
        project_workspace.enable_code_index(self.root, "demo")
        self.pp = project_workspace.paths_for(self.root, "demo")
        self.repo = self.pp.project_dir / "repo"

    def git_fixture(self, repo: Path, symbol: str = "ready_symbol") -> Path:
        repo.mkdir(parents=True, exist_ok=True)
        source = repo / "main.py"
        source.write_text(f"def {symbol}():\n    return 1\n", encoding="utf-8")
        for args in (
            ["init", "-q"],
            ["add", "."],
            ["-c", "user.name=Awoki Test", "-c", "user.email=awoki@example.invalid", "commit", "-qm", "fixture"],
        ):
            subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)
        return source

    def register_git(self, name: str, symbol: str) -> Path:
        repo = self.repo / name
        self.git_fixture(repo, symbol)
        project_workspace.project_repo_add(self.root, "demo", name, f"repo/{name}")
        return repo

    def register_corpus(self, name: str = "corpus", symbol: str = "corpus_symbol") -> Path:
        corpus = self.pp.sources_dir / name
        corpus.mkdir(parents=True)
        source = corpus / "main.py"
        source.write_text(f"def {symbol}():\n    return 1\n", encoding="utf-8")
        project_workspace.project_source_add(self.root, "demo", name, f"sources/{name}")
        return source

    def search(self, query: str = "ready_symbol", **kwargs):
        options = {"mode": "exact", "use_qdrant": False, "use_reranker": False, **kwargs}
        return harness_core.codebase_search(
            query, name="demo", defer_index_refresh=True, paths=self.paths, **options,
        )

    @contextmanager
    def no_inline_index(self):
        with mock.patch.object(engine, "ensure_current", side_effect=AssertionError("inline refresh")), \
             mock.patch.object(engine, "index_project_code", side_effect=AssertionError("inline parsing")):
            yield

    def assert_pending(self, result, status="refresh_started") -> None:
        self.assertEqual(result["status"], status, result)
        self.assertIs(result["search_performed"], False)
        self.assertIs(result["index_refresh_required"], True)
        self.assertEqual(result["refresh"]["job"]["job_id"], "fixture-index-job")
        self.assertEqual(result["recommended_action"], {
            "tool": "code_index_refresh_status",
            "arguments": {"name": "demo", "job_id": "fixture-index-job"},
        })
        self.assertFalse(result.get("hits"))

    def test_missing_index_returns_job_without_inline_parse_or_deep_verify(self):
        self.git_fixture(self.repo)
        with self.no_inline_index(), mock.patch.object(
            engine, "_deep_index_status", side_effect=AssertionError("unnecessary deep scan"),
        ):
            result = self.search()
        self.assert_pending(result)
        self.start.assert_called_once_with(self.root, "demo", repo="default", source_id="", force=False)

    def test_existing_job_is_adopted_with_recovery_action(self):
        self.git_fixture(self.repo)
        self.start.return_value = {"status": "already_running", "job": {"job_id": "fixture-index-job"}}
        with self.no_inline_index():
            result = self.search()
        self.assert_pending(result, status="already_running")
        self.start.assert_called_once()

    def test_dirty_git_search_recovers_after_refresh_without_permanent_deferral(self):
        source = self.git_fixture(self.repo)
        source.write_text("def dirty_symbol():\n    return 2\n", encoding="utf-8")
        indexed = engine.index_project_code(self.paths, "demo", include_qdrant=False)
        self.assertTrue(indexed["branch"]["dirty"])
        self.assertFalse(engine._search_index_readiness(self.paths, "demo")["lexical_current"])
        with self.no_inline_index(), mock.patch.object(
            engine, "_deep_index_status", wraps=engine._deep_index_status,
        ) as deep:
            result = self.search("dirty_symbol")
        self.assertEqual(result["status"], "ok", result)
        self.assertTrue(result["hits"])
        deep.assert_called_once()
        self.assertIs(deep.call_args.kwargs["verify_qdrant"], False)
        self.start.assert_not_called()

        source.write_text("def changed_symbol():\n    return 3\n", encoding="utf-8")
        with self.no_inline_index():
            pending = self.search("changed_symbol")
        self.assert_pending(pending)
        self.start.assert_called_once()

        engine.index_project_code(self.paths, "demo", include_qdrant=False)
        self.start.reset_mock()
        with self.no_inline_index():
            recovered = self.search("changed_symbol")
        self.assertEqual(recovered["status"], "ok", recovered)
        self.assertTrue(recovered["hits"])
        self.start.assert_not_called()

    def test_clean_current_git_reuses_index_without_deep_verify(self):
        self.git_fixture(self.repo)
        engine.index_project_code(self.paths, "demo", include_qdrant=False)
        with self.no_inline_index(), mock.patch.object(
            engine, "_deep_index_status", side_effect=AssertionError("clean snapshot rescanned"),
        ):
            result = self.search()
        self.assertEqual(result["status"], "ok", result)
        self.assertTrue(result["hits"])
        self.start.assert_not_called()

    def test_existing_non_mcp_no_refresh_call_still_deep_verifies(self):
        self.git_fixture(self.repo)
        engine.index_project_code(self.paths, "demo", include_qdrant=False)
        with self.no_inline_index(), mock.patch.object(
            engine, "_deep_index_status", wraps=engine._deep_index_status,
        ) as deep:
            result = engine.search_project_code(
                self.paths, "demo", "ready_symbol", mode="exact", ensure_index=False,
                include_qdrant=False, use_qdrant=False, use_reranker=False,
            )
        self.assertEqual(result["status"], "ok", result)
        self.assertTrue(result["hits"])
        deep.assert_called_once()
        self.start.assert_not_called()

    def test_non_git_content_is_searchable_and_changed_content_defers(self):
        source = self.register_corpus()
        engine.index_project_code(self.paths, "demo", source="corpus", include_qdrant=False)
        with self.no_inline_index():
            result = self.search("corpus_symbol", source_id="corpus")
        self.assertEqual(result["status"], "ok", result)
        self.assertTrue(result["hits"])
        self.start.assert_not_called()

        source.write_text("def updated_corpus_symbol():\n    return 2\n", encoding="utf-8")
        with self.no_inline_index():
            result = self.search("updated_corpus_symbol", source_id="corpus")
        self.assert_pending(result)
        self.start.assert_called_once_with(self.root, "demo", repo="", source_id="corpus", force=False)
        engine.index_project_code(self.paths, "demo", source="corpus", include_qdrant=False)
        self.start.reset_mock()
        with self.no_inline_index():
            result = self.search("updated_corpus_symbol", source_id="corpus")
        self.assertEqual(result["status"], "ok", result)
        self.assertTrue(result["hits"])
        self.start.assert_not_called()

    def test_query_not_found_and_vector_failure_do_not_start_structural_jobs(self):
        self.git_fixture(self.repo)
        engine.index_project_code(self.paths, "demo", include_qdrant=False)
        with self.no_inline_index():
            missing = self.search("absent_source -> absent_target", mode="path")
            unavailable = self.search(
                "how is work processed", mode="conceptual", use_qdrant=True, strict_backends=True,
            )
        self.assertEqual(missing["status"], "not_found", missing)
        self.assertFalse(missing.get("index_refresh_required"))
        self.assertEqual(unavailable["status"], "backend_unavailable", unavailable)
        self.assertEqual(unavailable["backend"], "qdrant")
        self.start.assert_not_called()

    def test_git_source_alias_schedules_repository_job(self):
        self.register_git("pending", "pending_symbol")
        with self.no_inline_index():
            result = self.search("pending_symbol", source_id="pending")
        self.assert_pending(result)
        self.start.assert_called_once_with(self.root, "demo", repo="pending", source_id="", force=False)

    def test_refresh_uses_same_canonical_selectors_as_search(self):
        self.register_git("pending", "pending_symbol")
        self.register_corpus()
        cases = (
            ({"repo": " pending "}, "pending", ""),
            ({"source_id": " pending "}, "pending", ""),
            ({"source_id": " corpus "}, "", "corpus"),
        )
        for selector, repo, source_id in cases:
            with self.subTest(selector=selector), self.no_inline_index():
                self.start.reset_mock()
                self.assert_pending(self.search(**selector))
                self.start.assert_called_once_with(
                    self.root, "demo", repo=repo, source_id=source_id, force=False,
                )

    def test_multi_repository_search_keeps_hits_and_pending_job_details(self):
        self.register_git("ready", "shared_symbol")
        self.register_git("pending", "pending_symbol")
        engine.index_project_code(self.paths, "demo", repo="ready", include_qdrant=False)
        with self.no_inline_index():
            result = self.search("shared_symbol")
        self.assertEqual(result["status"], "partial", result)
        self.assertTrue(result["hits"])
        scopes = {row["repo_id"]: row for row in result["repositories"]}
        self.assertTrue(all(hit["source_id"] == "ready" for hit in result["hits"]))
        self.assertTrue(all(hit["repo_id"] == scopes["ready"]["branch"]["repo_id"] for hit in result["hits"]))
        self.assertEqual(scopes["ready"]["status"], "ok")
        self.assertEqual(scopes["pending"]["status"], "refresh_started")
        self.assertIs(scopes["pending"]["search_performed"], False)
        self.assertEqual(scopes["pending"]["refresh"]["job"]["job_id"], "fixture-index-job")
        self.assertEqual(scopes["pending"]["recommended_action"]["arguments"]["job_id"], "fixture-index-job")
        self.start.assert_called_once_with(self.root, "demo", repo="pending", source_id="", force=False)

    def test_mixed_source_search_keeps_hits_and_pending_corpus_job(self):
        self.register_git("ready", "shared_symbol")
        self.register_corpus()
        engine.index_project_code(self.paths, "demo", repo="ready", include_qdrant=False)
        with self.no_inline_index():
            result = self.search("shared_symbol")
        self.assertEqual(result["status"], "partial", result)
        self.assertTrue(result["hits"])
        scopes = {row["source_id"]: row for row in result["sources"]}
        self.assertEqual(scopes["ready"]["status"], "ok")
        self.assertEqual(scopes["corpus"]["status"], "refresh_started")
        self.assertIs(scopes["corpus"]["search_performed"], False)
        self.assertEqual(scopes["corpus"]["refresh"]["job"]["job_id"], "fixture-index-job")
        self.assertEqual(scopes["corpus"]["recommended_action"]["arguments"]["job_id"], "fixture-index-job")
        self.start.assert_called_once_with(self.root, "demo", repo="", source_id="corpus", force=False)

    @unittest.skipUnless(importlib.util.find_spec("mcp") is not None, "MCP dependency required for server boundary")
    def test_public_server_always_defers_index_refresh_without_public_opt_out(self):
        import server

        self.assertNotIn("defer_index_refresh", inspect.signature(server.codebase_search).parameters)
        with mock.patch.object(server, "core_codebase_search", return_value={"status": "ok", "hits": []}) as call:
            server.codebase_search("ready_symbol", name="demo", mode="lexical")
        self.assertIs(call.call_args.kwargs["defer_index_refresh"], True)


if __name__ == "__main__":
    unittest.main()
