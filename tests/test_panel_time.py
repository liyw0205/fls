import unittest
from datetime import datetime, timezone
from unittest.mock import Mock, patch

from tests.test_notify_action_recovery import isolated_app


class PanelTimeTests(unittest.TestCase):
    def test_zero_timezone_is_preserved_by_all_panel_time_readers(self):
        with isolated_app():
            from fls_manager import config

            config.save_config({"timezone_offset_hours": 0, "panel_time_offset_seconds": 0})
            self.assertEqual(config.get_timezone_offset_hours(), 0)
            self.assertEqual(config.get_panel_timezone_text(), "UTC+0")
            self.assertEqual(config.panel_now().utcoffset().total_seconds(), 0)

    def test_network_sample_is_explicit_and_closes_head_without_reading_body(self):
        from fls_manager import network_time

        response = Mock(status_code=200, headers={"Date": "Sun, 29 Nov 2026 00:00:00 GMT"})
        with patch.object(network_time.requests, "head", return_value=response) as head, patch.object(
            network_time.requests, "get",
        ) as get:
            sample = network_time.fetch_network_utc_time()
        self.assertEqual(sample, datetime(2026, 11, 29, tzinfo=timezone.utc))
        self.assertFalse(head.call_args.kwargs["allow_redirects"])
        self.assertEqual(head.call_args.kwargs["timeout"], (2, 2))
        get.assert_not_called()
        response.close.assert_called_once()
        response.iter_content.assert_not_called()

    def test_missing_head_date_closes_both_responses_and_uses_header_only_get(self):
        from fls_manager import network_time

        head = Mock(status_code=200, headers={})
        get = Mock(status_code=200, headers={"Date": "Sun, 29 Nov 2026 02:00:00 +0200"})
        with patch.object(network_time.requests, "head", return_value=head), patch.object(
            network_time.requests, "get", return_value=get,
        ) as fetch:
            self.assertEqual(network_time.fetch_network_utc_time(), datetime(2026, 11, 29, tzinfo=timezone.utc))
        self.assertTrue(fetch.call_args.kwargs["stream"])
        self.assertFalse(fetch.call_args.kwargs["allow_redirects"])
        head.close.assert_called_once()
        get.close.assert_called_once()
        get.iter_content.assert_not_called()

    def test_method_not_allowed_closes_head_before_fallback(self):
        from fls_manager import network_time

        head = Mock(status_code=405, headers={})
        get = Mock(status_code=200, headers={"Date": "Sun, 29 Nov 2026 00:00:00 GMT"})

        def fallback(*args, **kwargs):
            head.close.assert_called_once()
            return get

        with patch.object(network_time.requests, "head", return_value=head), patch.object(
            network_time.requests, "get", side_effect=fallback,
        ):
            self.assertEqual(network_time.fetch_network_utc_time().hour, 0)
        get.close.assert_called_once()

    def test_failed_source_is_closed_before_using_the_next_fixed_source(self):
        from fls_manager import network_time

        bad = Mock(status_code=503, headers={})
        good = Mock(status_code=200, headers={"Date": "Sun, 29 Nov 2026 00:00:00 GMT"})
        with patch.object(network_time.requests, "head", side_effect=[bad, good]) as head, patch.object(
            network_time.requests, "get",
        ) as get:
            network_time.fetch_network_utc_time()
        self.assertEqual([call.args[0] for call in head.call_args_list], list(network_time.SOURCES[:2]))
        bad.close.assert_called_once()
        good.close.assert_called_once()
        get.assert_not_called()

    def test_late_success_does_not_calibrate_from_an_expired_sample(self):
        from fls_manager import network_time

        response = Mock(status_code=200, headers={"Date": "Sun, 29 Nov 2026 00:00:00 GMT"})
        with patch.object(network_time.time, "monotonic", side_effect=[0, 0, 13]), patch.object(
            network_time.requests, "head", return_value=response,
        ):
            with self.assertRaisesRegex(RuntimeError, "network time unavailable"):
                network_time.fetch_network_utc_time()
        response.close.assert_called_once()

    def test_web_time_helper_reports_fixed_error_without_upstream_details(self):
        with isolated_app():
            from fls_manager.routes.about import helpers

            with patch.object(helpers, "sample_network_utc_time", side_effect=RuntimeError("upstream-secret")):
                with self.assertRaises(RuntimeError) as raised:
                    helpers.fetch_network_utc_time()
            self.assertNotIn("upstream-secret", str(raised.exception))

    def test_redirect_and_invalid_date_never_become_a_successful_sample(self):
        from fls_manager import network_time

        for status, date in ((302, "Sun, 29 Nov 2026 00:00:00 GMT"),
                             (200, "Sun, 29 Nov 2026 00:00:00"), (200, "x" * 129),
                             (200, "not-a-date"), (503, "Sun, 29 Nov 2026 00:00:00 GMT")):
            with self.subTest(status=status, date=date):
                response = Mock(status_code=status, headers={"Date": date})
                with patch.object(network_time.requests, "head", return_value=response), patch.object(
                    network_time.requests, "get", return_value=response,
                ):
                    with self.assertRaisesRegex(RuntimeError, "network time unavailable"):
                        network_time.fetch_network_utc_time()
                self.assertTrue(response.close.called)

    def test_deadline_stops_fallback_and_does_not_expose_upstream_error(self):
        from fls_manager import network_time

        response = Mock(status_code=200, headers={})
        with patch.object(network_time.time, "monotonic", side_effect=[0, 0, 12]), patch.object(
            network_time.requests, "head", return_value=response,
        ) as head, patch.object(network_time.requests, "get") as get:
            with self.assertRaisesRegex(RuntimeError, "network time unavailable"):
                network_time.fetch_network_utc_time()
        head.assert_called_once()
        get.assert_not_called()
        response.close.assert_called_once()
        with patch.object(network_time.requests, "head", side_effect=OSError("credential-secret")):
            with self.assertRaises(RuntimeError) as raised:
                network_time.fetch_network_utc_time()
        self.assertNotIn("credential-secret", str(raised.exception))
