import copy
from unittest.mock import Mock, patch

from bridge.config import DEFAULT, atomic_json, load, validate
from bridge.service import Service
from bridge.watch import Monitor, PollingWatch
from test_bridge import Fixture


class ScanPolicyTests(Fixture):
    def service(self, startup=False, reconnect=False):
        config = copy.deepcopy(self.config)
        config['sync'].update(scan_on_startup=startup, scan_on_reconnect=reconnect,
                              interval_seconds=43200, watch_mode='off')
        config['libraries'][0]['cloud_path'] = '/115/pt'
        atomic_json(self.data/'config.json', config)
        service = Service(self.data)
        self.addCleanup(service.state.db.close)
        return service

    def run_once(self, service):
        with patch.object(service.stop_event, 'wait', side_effect=lambda _:service.stop_event.set()):
            service.run()

    def test_disabled_startup_waits_for_interval_without_touching_source(self):
        service = self.service()
        with patch.object(service, 'perform') as perform, patch('bridge.paths.walk', side_effect=AssertionError('unexpected traversal')):
            self.run_once(service)
        perform.assert_not_called()
        self.assertFalse(service.pending)
        self.assertFalse(service.native.watchers)

    def test_periodic_scan_is_scheduled_after_the_complete_interval(self):
        service = self.service()
        service.started = 1000
        self.assertFalse(service.full_due(service.config['libraries'][0], 1000+43199))
        with patch('bridge.service.time.time', return_value=1000+43200):
            self.run_once(service)
        self.assertEqual(set(service.pending), {('pt', '')})
        # Queued once: the next loop does not queue it again before another interval.
        self.assertFalse(service.full_due(service.config['libraries'][0], 1000+43200+60))

    def full_scan(self, service, started):
        service.state.execute("INSERT INTO scans(library,scope,started,finished,status) VALUES('pt','',?,?,'complete')",
                              (started, started+60))

    def test_interval_counts_from_the_last_full_scan_not_the_restart(self):
        service = self.service()
        lib = service.config['libraries'][0]
        self.full_scan(service, 1000)
        service.started = 40000  # restarted later: the timer must not start over
        self.assertFalse(service.full_due(lib, 1000+43199))
        self.assertTrue(service.full_due(lib, 1000+43200))

    def test_library_interval_overrides_the_global_one(self):
        service = self.service()
        lib = service.config['libraries'][0]
        lib['full_scan_interval_seconds'] = 7*86400
        self.full_scan(service, 1000)
        self.assertFalse(service.full_due(lib, 1000+6*86400))
        self.assertTrue(service.full_due(lib, 1000+7*86400))

    def test_fixed_time_of_day(self):
        import datetime
        service = self.service()
        lib = service.config['libraries'][0]
        service.config['sync'].update(full_scan_time='04:00', interval_seconds=86400)
        ts = lambda *a: datetime.datetime(2026, 12, *a).timestamp()
        self.full_scan(service, ts(9, 13, 39))  # last one ran in the afternoon
        self.assertFalse(service.full_due(lib, ts(9, 23, 0)))
        self.assertFalse(service.full_due(lib, ts(10, 3, 59)))
        self.assertTrue(service.full_due(lib, ts(10, 4, 0)))
        self.full_scan(service, ts(10, 5, 15))  # started late behind other libraries
        self.assertFalse(service.full_due(lib, ts(11, 3, 59)))
        self.assertTrue(service.full_due(lib, ts(11, 4, 0)))
        lib['full_scan_interval_seconds'] = 7*86400
        self.assertFalse(service.full_due(lib, ts(16, 4, 0)))
        self.assertTrue(service.full_due(lib, ts(17, 4, 0)))

    def test_schedule_fields_are_validated_and_migrated(self):
        config = copy.deepcopy(self.config)
        del config['sync']['full_scan_time']; del config['libraries'][0]['full_scan_interval_seconds']
        path = self.data/'legacy2.json'; atomic_json(path, config)
        upgraded = load(path)
        self.assertEqual(upgraded['sync']['full_scan_time'], '')
        self.assertEqual(upgraded['libraries'][0]['full_scan_interval_seconds'], 0)
        for value in ('4:00', '24:00', '04:60', 400, None):
            invalid = copy.deepcopy(DEFAULT); invalid['sync']['full_scan_time'] = value
            with self.subTest(value=value), self.assertRaises(ValueError):validate(invalid)
        for value in (-1, 60, 2592001, 1.5, True):
            invalid = copy.deepcopy(DEFAULT); invalid['libraries'][0]['full_scan_interval_seconds'] = value
            with self.subTest(value=value), self.assertRaises(ValueError):validate(invalid)

    def test_default_startup_still_schedules_full_scan(self):
        service = self.service(startup=True)
        self.run_once(service)
        self.assertEqual(set(service.pending), {('pt', '')})

    def test_cloud_initial_connection_and_reconnection_can_both_skip_full_scan(self):
        service = self.service()
        service.monitor.connected(); service.monitor.connected()
        self.assertFalse(service.pending)
        service.discover()
        service.change({'path':'/115/pt/Film/episode.mkv', 'new_path':'', 'type':0})
        self.assertEqual(set(service.pending), {('pt', 'Film')})

    def test_reconnect_policy_is_independent_from_initial_connection(self):
        service = self.service(reconnect=True)
        service.monitor.connected()
        self.assertFalse(service.pending)
        service.monitor.connected()
        self.assertEqual(set(service.pending), {('pt', '')})

    def test_native_ready_respects_policy_but_real_root_events_still_scan(self):
        service = self.service()
        ready = service.monitor_ready()
        ready('pt'); ready('pt')
        self.assertFalse(service.pending)
        service.schedule('pt', '')
        self.assertEqual(set(service.pending), {('pt', '')})

    def test_polling_baseline_skips_index_scan_but_file_changes_are_processed(self):
        service = self.service()
        callback = Mock()
        watcher = PollingWatch(self.lib, callback, Mock(), 30, [], ready=service.monitor_ready())
        watcher.once()
        self.assertFalse(service.pending)
        callback.assert_not_called()
        self.file('Film/episode.mkv'); watcher.once()
        callback.assert_called_once_with('pt', 'Film')

    def test_monitor_wires_ready_callback_for_linux_and_windows(self):
        service = self.service()
        config = copy.deepcopy(service.config); config['sync']['watch_mode'] = 'auto'
        ready = service.monitor_ready()
        with patch('bridge.watch.os.name', 'posix'), patch('bridge.watch.sys.platform', 'linux'), patch('bridge.linux_watch.InotifyWatch') as watcher:
            Monitor(config, Mock(), Mock(), ready=ready)
            self.assertIs(watcher.call_args.kwargs['ready'], ready)
        with patch('bridge.watch.os.name', 'nt'), patch('bridge.native_watch.NativeMonitor') as watcher:
            Monitor(config, Mock(), Mock(), ready=ready)
            self.assertIs(watcher.call_args.kwargs['ready'], ready)

    def test_manual_scan_and_configuration_apply_do_not_depend_on_startup_scan(self):
        service = self.service()
        service.save_config(service.config)
        self.assertFalse(service.pending)
        job = service.submit('scan', 'pt')
        with patch.object(service, 'perform', return_value=[]) as perform:
            self.run_once(service)
        perform.assert_called_once_with('scan', 'pt')
        self.assertEqual(service.jobs[job['id']]['status'], '完成')

    def test_legacy_configuration_and_boolean_validation(self):
        config = copy.deepcopy(self.config)
        for key in ('scan_on_startup', 'scan_on_reconnect'):del config['sync'][key]
        path = self.data/'legacy.json'; atomic_json(path, config)
        upgraded = load(path)
        self.assertTrue(upgraded['sync']['scan_on_startup'])
        self.assertTrue(upgraded['sync']['scan_on_reconnect'])
        for key in ('scan_on_startup', 'scan_on_reconnect'):
            for value in (0, 1, 'false', None):
                with self.subTest(key=key, value=value):
                    invalid = copy.deepcopy(DEFAULT); invalid['sync'][key] = value
                    with self.assertRaises(ValueError):validate(invalid)

    def test_grace_follow_up_is_scheduled_per_folder(self):
        service = self.service()
        service.config['sync'].update(cleanup_enabled=True, delete_grace_seconds=3600)
        rows = [{'rel': 'Film (2020)/Film.mkv', 'missing_since': 1000.0},
                {'rel': 'Film (2020)/Film.zh.srt', 'missing_since': 1500.0},
                {'rel': 'Other (2021)/Other.mkv', 'missing_since': None},
                {'rel': 'Loose.mkv', 'missing_since': 1000.0}]
        with patch.object(service.state, 'rows', return_value=rows), \
             patch('bridge.service.time.time', return_value=1000.0), \
             patch('bridge.service.time.monotonic', return_value=50.0):
            service.schedule_grace('pt')
        # Root-level files are left to the full scan; the folder runs when its first grace ends.
        self.assertEqual(set(service.pending), {('pt', 'Film (2020)')})
        self.assertEqual(service.pending[('pt', 'Film (2020)')]['due'], 50.0+3600+30)

    def test_deferred_request_never_postpones_a_normal_scan(self):
        service = self.service()
        with patch('bridge.service.time.monotonic', return_value=100.0):
            service.schedule('pt', 'Film', 'later', delay=3600)
            service.schedule('pt', 'Film', 'now')
        self.assertEqual(service.pending[('pt', 'Film')]['due'], 100.0+service.config['sync']['debounce_seconds'])
        with patch('bridge.service.time.monotonic', return_value=100.0):
            service.schedule('pt', 'Film', 'later again', delay=3600)
        self.assertEqual(service.pending[('pt', 'Film')]['due'], 100.0+service.config['sync']['debounce_seconds'])
