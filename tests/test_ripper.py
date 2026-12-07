"""Ripper coordination with supplied review and application services."""
from contextlib import ExitStack
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import discs
TMP = discs.setup_env({})
import ripper
import rip_all


class RipperServices(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        for name in ('ON_TITLES', 'ON_EJECT', 'ON_DONE', 'ON_LOW_SPACE', 'ON_CHOOSE', 'ON_ERROR'):
            self.stack.enter_context(patch.object(rip_all, name, []))
        self.stack.enter_context(patch.object(ripper, 'read_config', return_value={
            'auto_rip': True, 'offer_error_reports': False}))
        self.thread = self.stack.enter_context(patch.object(ripper.threading, 'Thread'))
        self.review = SimpleNamespace(
            RIP_ROOT=TMP / 'rip', JOBS={}, UPDATING=False,
            list_plans=Mock(return_value=[]), plan_new_folders=Mock(return_value=1))
        self.notify = Mock()
        self.setup = Mock(return_value=[{'name': 'Fixture', 'ok': True}])
        self.stats = Mock(return_value={'discs': 3})
        self.active = Mock(return_value=[])
        self.ripper = ripper.Ripper(
            review=self.review, notify=self.notify, weekly_recap=Mock(),
            setup_check=self.setup, job_stats=self.stats, rips_in_progress=self.active)

    def test_state_uses_supplied_services_and_refreshes_leftovers(self):
        with patch.object(ripper.health, 'leftovers', return_value=[123]) as leftovers, \
                patch.object(ripper.health, 'makemkv_window_open', return_value=True):
            state = self.ripper.state()
            self.assertTrue(state['auto'])
            self.assertEqual(state['stats'], {'discs': 3})
            self.assertEqual(state['setup'], [{'name': 'Fixture', 'ok': True}])
            self.assertEqual(state['leftover_makemkv'], 1)
            self.assertTrue(state['makemkv_open'])
            self.stats.assert_called_once_with(0, 0)
            self.active.assert_called_once_with(self.review.RIP_ROOT)
            self.ripper.state()
            leftovers.assert_called_once()
            self.ripper.leftovers.update(t=0.0)
            self.ripper.state()
            self.assertEqual(leftovers.call_count, 2)

    def test_completion_callback_plans_and_notifies(self):
        self.assertEqual(rip_all.ON_TITLES, [self.ripper.refine_guess])
        self.assertEqual(rip_all.ON_EJECT, [self.ripper.after_eject])
        self.thread.assert_called_once_with(target=self.ripper.loop, daemon=True)
        self.thread.return_value.start.assert_called_once()
        rip_all.ON_DONE[0]({'disc_label': 'DISC', 'drive': 'fixture', 'status': 'ok'}, TMP)
        self.review.plan_new_folders.assert_called_once()
        self.notify.assert_called_once()
        title, message = self.notify.call_args.args
        self.assertEqual(title, 'fixture finished')
        self.assertIn('DISC is ripped and waiting in Review', message)

    def test_pending_request_reports_setup_failure(self):
        self.ripper.rip_request = {'state': 'pending'}
        self.ripper.rip_once = True
        def fail_setup():
            self.ripper.cfg, self.ripper.error = None, 'No rip folder configured'
        self.ripper.load = fail_setup
        self.ripper.wake = Mock()
        self.ripper.wake.wait.side_effect = lambda _: self.ripper.stopping.set()
        self.ripper.loop()
        self.assertEqual(self.ripper.rip_request, {
            'state': 'failed', 'message': 'No rip folder configured'})
        self.assertFalse(self.ripper.rip_once)


if __name__ == '__main__':
    unittest.main()
