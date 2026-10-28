"""The lightweight procedure uses existing memory, not a new checkpoint store.

These checks exercise persistence/routing, not a model's semantic judgment.
"""
import json
from pathlib import Path
import unittest
from unittest import mock

import harness_core as core
import project_workspace
import test_memory_recall


ROOT = Path(__file__).resolve().parents[2]


class InvestigationCheckpointTests(unittest.TestCase):
    setUp = test_memory_recall.MemoryRecallTests.setUp
    save = test_memory_recall.MemoryRecallTests.save
    get = test_memory_recall.MemoryRecallTests.get

    def test_entry_points_route_plain_checkpoint_without_formal_task(self):
        skill = (ROOT / '.opencode/skills/project-continuity/SKILL.md').read_text()
        command = (ROOT / '.opencode/commands/project.md').read_text()
        policy = (ROOT / '.harness/AGENT_CORE.md').read_text()
        self.assertIn('Lightweight investigation checkpoint', skill)
        self.assertIn('checkpoint this investigation', command)
        self.assertIn('no formal task', command)
        self.assertIn('project-continuity', policy)
        self.assertLessEqual(len(policy), 3000)
        for phrase in ('at initial capture', 'Rejected lead:', 'state="closed"',
                       'based_on=[cont_...]', 'record_ids', 'newest user direction',
                       'partial/rejected', 'dated snapshots', 'before a planned pause',
                       'Never edit', 'SITUATION.md', 'after every tool call'):
            self.assertIn(phrase, skill)

    def test_checkpoint_retains_observation_caveats_and_next_check_on_exact_resume(self):
        observation = self.save('Router delegates to a callback', kind='observation',
            sources=[{'repo': 'web', 'path': 'router.ts'}], confidence='low',
            uncertainty=['Callback authorization was not inspected.'])
        before = self.pp.continuity.read_bytes()
        checkpoint = self.save('Checkpoint: callback boundary — behavior inside callback unknown',
            kind='reflection', tags=['investigation-checkpoint', 'callback'],
            details='Question/scope: web router. Established: callback invoked. '
                    'Unknown: callback authorization. Leads: unresolved callback implementation.',
            likely_continuation='Inspect the configured callback implementation.',
            based_on=[observation['id']])
        self.assertEqual(checkpoint['status'], 'captured')
        self.assertTrue(self.pp.continuity.read_bytes().startswith(before))
        self.assertEqual(checkpoint['sources'], observation['sources'])
        self.assertEqual(checkpoint['uncertainty'], observation['uncertainty'])
        self.assertEqual(checkpoint['confidence'], 'low')
        # Reconstruct paths as a new caller would; exact read has no semantic backend.
        paths = core.HarnessPaths(self.root, self.root / 'global')
        with mock.patch.object(core.rag_backend, 'search_qdrant') as remote:
            recalled = core.project_search(name='demo', record_ids=[checkpoint['id']], paths=paths)['records'][0]
        remote.assert_not_called()
        self.assertEqual(recalled['details'], checkpoint['details'])
        self.assertEqual(recalled['likely_continuation'], checkpoint['likely_continuation'])
        self.assertEqual(recalled['qualifications']['uncertainty'], observation['uncertainty'])
        self.assertFalse(recalled['source_freshness']['claim_verified'])

    def test_rejected_lead_is_retired_and_not_a_continuation(self):
        lead = self.save('Maybe the guarded route ignores the check', kind='hypothesis',
            likely_continuation='Check whether the guarded route ignores authorization.')
        before = self.pp.continuity.read_bytes()
        rejected = self.save('Rejected lead: guarded route does check the result',
            kind='correction', supersedes=[lead['id']], state='closed',
            sources=[{'repo': 'web', 'path': 'router.ts'}],
            uncertainty=['Deployed behavior was not tested.'])
        self.assertEqual(rejected['status'], 'captured')
        self.assertTrue(self.pp.continuity.read_bytes().startswith(before))
        records = project_workspace.continuity_records(self.pp)
        self.assertNotIn(lead['id'], [r['id'] for r in records])
        self.assertNotIn(lead['likely_continuation'], project_workspace._continuations(records, self.pp))
        restored = self.get([rejected['id']])['records'][0]
        self.assertEqual(restored['state'], 'closed')
        self.assertEqual(restored['supersedes'], [lead['id']])
        self.assertIn('Rejected lead:', self.pp.handoff.read_text())

    def test_terminal_checkpoint_states_do_not_resume_finished_work(self):
        lead = self.save('Open lead: callback configuration remains unresolved',
            kind='hypothesis', state='unresolved',
            likely_continuation='Inspect the unresolved callback configuration.')
        for state in ('done', 'complete', 'completed', 'closed', 'resolved',
                      'superseded', 'retired', 'cancelled', 'canceled'):
            with self.subTest(state=state):
                checkpoint = self.save(f'Checkpoint: terminal investigation branch {state}',
                    kind='reflection', tags=['investigation-checkpoint'], state=state,
                    likely_continuation=f'Repeat finished branch {state}.')
                self.assertEqual(checkpoint['status'], 'captured')
                projection = project_workspace.continuity.load_goal_projection(self.pp.memory_dir, 'demo')
                self.assertNotIn(checkpoint['id'], [row['record_id'] for row in projection['checkpoints']])
                choices = project_workspace._continuations(project_workspace.continuity_records(self.pp), self.pp)
                self.assertNotIn(checkpoint['likely_continuation'], choices)
                self.assertIn(lead['likely_continuation'], choices)
                for path in (self.pp.situation, self.pp.handoff):
                    generated = path.read_text()
                    self.assertNotIn(checkpoint['likely_continuation'], generated)
                    self.assertIn(lead['likely_continuation'], generated)

    def test_explicit_checkpoint_advice_does_not_create_a_goal_or_reject_exploration(self):
        result = self.save('Callback boundary remains open', kind='reflection',
                           tags=['investigation-checkpoint'])
        self.assertEqual(result['status'], 'captured')
        advice = ' '.join(result['capture_advice'])
        self.assertIn('likely_continuation', advice)
        self.assertIn('Exploration can have no goal', advice)
        self.assertEqual(project_workspace.continuity.load_goal_projection(self.pp.memory_dir, 'demo')['status'], 'none')
        record = self.get([result['id']])['records'][0]
        self.assertEqual(record['likely_continuation'], '')
        self.assertNotIn('capture_advice', record)

    def test_checkpoint_advice_is_bounded_to_missing_saved_fields(self):
        self.save('Inspect callback ordering without editing the source', kind='direction')
        result = self.save('Callback checkpoint with next action', kind='reflection',
                           tags=['investigation-checkpoint'], likely_continuation='Inspect callback implementation.')
        self.assertFalse(result['capture_advice'])
        for index, fields in enumerate(({}, {'state': 'closed', 'tags': ['investigation-checkpoint']},
                                       {'state': 'checkpoint', 'index_policy': 'no_rag'})):
            with self.subTest(fields=fields):
                result = self.save(f'Ordinary or retired note {index}', **fields)
                self.assertNotIn('next-check', ' '.join(result.get('capture_advice', [])))

    def test_checkpoint_advice_survives_batch_result_projection(self):
        result = self.save('', items=[{'summary': 'Initial source inspection', 'kind': 'reflection',
                                      'tags': ['investigation-checkpoint']}])
        self.assertEqual(result['written'], 1)
        self.assertTrue(any('likely_continuation' in advice for advice in result['items'][0]['capture_advice']))

    def test_saved_checkpoint_is_acknowledged_when_generated_file_is_unwritable(self):
        for field in ('situation', 'handoff'):
            with self.subTest(field=field):
                path = getattr(self.pp, field)
                path.unlink()
                path.mkdir()
                summary = f'Checkpoint: preserve exact ID despite blocked {field}'
                with mock.patch.object(project_workspace, '_run_capture_hook') as index_hook:
                    saved = self.save(summary, kind='reflection', tags=['investigation-checkpoint'])
                index_hook.assert_not_called()
                self.assertEqual(saved['status'], 'captured')
                self.assertEqual(saved['capture_maintenance']['stage'], 'generated_views')
                self.assertEqual(saved['capture_maintenance']['error_type'], 'IsADirectoryError')
                self.assertTrue(saved['capture_maintenance']['canonical_record_saved'])
                self.assertEqual(saved['exact_index_sync']['status'], 'skipped')
                recalled = self.get([saved['id']])['records'][0]
                self.assertEqual(recalled['summary'], summary)
                before = self.pp.continuity.read_bytes()
                retried = self.save(summary, kind='reflection', tags=['investigation-checkpoint'])
                self.assertEqual(retried['status'], 'duplicate')
                self.assertEqual(retried['id'], saved['id'])
                self.assertEqual(self.pp.continuity.read_bytes(), before)
                path.rmdir()
                project_workspace.refresh_project_files(self.root, 'demo')
                self.assertIn(summary, path.read_text())

    def test_batch_keeps_saved_ids_and_maintenance_warnings_after_view_failure(self):
        self.pp.situation.unlink()
        self.pp.situation.mkdir()
        result = self.save('', items=[
            {'summary': 'Checkpoint: callback remains unresolved', 'kind': 'reflection',
             'tags': ['investigation-checkpoint']},
            {'summary': 'Independent observation: source uses a callback'},
        ])
        self.assertEqual(result['status'], 'captured')
        self.assertEqual(result['written'], 2)
        self.assertFalse(result['atomic'])
        ids = [row['id'] for row in result['items']]
        self.assertEqual(len(set(ids)), 2)
        for row in result['items']:
            self.assertEqual(row['status'], 'captured')
            self.assertEqual(row['capture_maintenance']['status'], 'warning')
            self.assertEqual(row['exact_index_sync']['status'], 'skipped')
        self.assertEqual(self.get(ids)['unavailable_ids'], [])

    def test_saved_id_survives_metadata_io_failures_without_exception_text(self):
        for function, stage in (('_bump_workspace', 'workspace_metadata'),
                                ('_update_attached_sessions_after_capture', 'session_metadata')):
            with self.subTest(stage=stage):
                with mock.patch.object(project_workspace, function, side_effect=PermissionError('PRIVATE_PATH_SENTINEL')), \
                        mock.patch.object(project_workspace, 'refresh_project_files') as refresh, \
                        mock.patch.object(project_workspace, '_run_capture_hook') as index_hook:
                    saved = self.save(f'Checkpoint: metadata failure at {stage}')
                self.assertEqual(saved['status'], 'captured')
                self.assertEqual(saved['capture_maintenance']['stage'], stage)
                self.assertEqual(saved['capture_maintenance']['error_type'], 'PermissionError')
                self.assertNotIn('PRIVATE_PATH_SENTINEL', json.dumps(saved))
                self.assertEqual(self.get([saved['id']])['unavailable_ids'], [])
                refresh.assert_not_called()
                index_hook.assert_not_called()

    def test_canonical_append_failure_is_not_reported_as_a_saved_checkpoint(self):
        before = self.pp.continuity.read_bytes()
        with mock.patch.object(project_workspace.continuity, 'append_record', side_effect=OSError('disk full')):
            with self.assertRaises(OSError):
                self.save('Checkpoint: append failed')
        self.assertEqual(self.pp.continuity.read_bytes(), before)

    def test_invalid_post_append_state_is_not_swallowed_as_storage_warning(self):
        with mock.patch.object(project_workspace, 'refresh_project_files', side_effect=ValueError('invalid state')):
            with self.assertRaises(ValueError):
                self.save('Checkpoint: invalid derived state still requires repair')

    def test_new_direction_precedes_old_checkpoint_suggestion(self):
        checkpoint = self.save('Checkpoint: callback boundary', kind='reflection',
            tags=['investigation-checkpoint', 'callback'],
            likely_continuation='Inspect callback authorization.')
        direction = self.save('Review documentation instead; do not inspect callback now.', kind='direction')
        choices = project_workspace._continuations(project_workspace.continuity_records(self.pp), self.pp)
        self.assertEqual(choices[0], direction['summary'])
        self.assertEqual(self.get([checkpoint['id']])['records'][0]['likely_continuation'],
                         checkpoint['likely_continuation'])

    def test_checkpoint_correction_preserves_history_without_silent_descendant_rewrite(self):
        parent = self.save('Callback not inspected', uncertainty=['Callback authorization unknown.'])
        checkpoint = self.save('Checkpoint: callback unknown', kind='reflection', based_on=[parent['id']])
        fixed = self.save('Callback source inspected; execution still untested', kind='correction',
            supersedes=[parent['id']], sources=[{'repo': 'web', 'path': 'callback.ts'}],
            uncertainty=['Runtime execution not observed.'])
        # Snapshot semantics: a parent correction is not a rewrite of its descendants.
        self.assertEqual(self.get([checkpoint['id']])['records'][0]['uncertainty'], parent['uncertainty'])
        before = self.pp.continuity.read_bytes()
        replacement = self.save('Checkpoint corrected: callback source inspected; runtime unknown',
            kind='correction', supersedes=[checkpoint['id']], tags=['investigation-checkpoint', 'callback'],
            sources=fixed['sources'], uncertainty=fixed['uncertainty'])
        self.assertEqual(replacement['status'], 'captured')
        self.assertTrue(self.pp.continuity.read_bytes().startswith(before))
        ids = [r['id'] for r in project_workspace.continuity_records(self.pp)]
        self.assertNotIn(checkpoint['id'], ids)
        self.assertIn(replacement['id'], ids)

    def test_casual_note_still_needs_no_checkpoint_fields(self):
        saved = self.save('Use concise headings')
        self.assertEqual(saved['status'], 'captured')
        self.assertEqual(saved['kind'], 'observation')
        self.assertEqual(saved['sources'], [])
        self.assertEqual(saved['uncertainty'], [])
        self.assertFalse(saved.get('likely_continuation'))

    def test_mixed_batch_rejection_preserves_journal_and_explains_reference_recovery(self):
        before = self.pp.continuity.read_bytes()
        rejected = self.save('', items=[{'summary': 'Source observation'}], evidence_refs=['ev_example'])
        self.assertEqual(rejected['status'], 'rejected')
        self.assertEqual(rejected['written'], 0)
        self.assertEqual(self.pp.continuity.read_bytes(), before)
        for phrase in ('INSIDE', 'Do not drop references or caveats', 'separate single notes'):
            self.assertIn(phrase, rejected['reason'])
