import unittest
import zoneinfo
from datetime import datetime, timedelta
from pathlib import PureWindowsPath
from sqlalchemy.engine import make_url


class RuntimePortabilityTests(unittest.TestCase):
    def test_windows_absolute_sqlite_path_uses_uri_slashes_and_preserves_drive(self):
        path=PureWindowsPath('C:/Users/runner/Temp/flight-radar-tests-123.db')
        url=make_url('sqlite:///'+path.as_posix())
        self.assertEqual(url.drivername,'sqlite')
        self.assertEqual(url.database,'C:/Users/runner/Temp/flight-radar-tests-123.db')

    def test_tzdata_fallback_preserves_taiwan_and_japan_offsets_without_os_database(self):
        original=zoneinfo.TZPATH
        try:
            zoneinfo.reset_tzpath(())
            self.assertEqual(zoneinfo.TZPATH,())
            taipei=zoneinfo.ZoneInfo.no_cache('Asia/Taipei')
            tokyo=zoneinfo.ZoneInfo.no_cache('Asia/Tokyo')
            self.assertEqual(datetime(2027,1,30,tzinfo=taipei).utcoffset(),timedelta(hours=8))
            self.assertEqual(datetime(2027,1,30,tzinfo=tokyo).utcoffset(),timedelta(hours=9))
        finally:
            zoneinfo.reset_tzpath(original)
            zoneinfo.ZoneInfo.clear_cache()
        self.assertEqual(zoneinfo.TZPATH,original)
