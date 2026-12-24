from datetime import datetime
from unittest.mock import Mock

import pytest

from pytapo import Tapo

DAY = 24 * 60 * 60


def camera(results=(), timeCorrection=0):
    mock = Mock()
    mock.getTimeCorrection.return_value = timeCorrection
    mock.getRecordingsUTC.return_value = list(results)
    return mock


def test_returns_newest_recording():
    newest = {"startTime": 300, "endTime": 320, "video_type": 2}
    tapo = camera(
        [
            {"search_video_results_1": {"startTime": 100, "endTime": 110}},
            {"search_video_results_2": newest},
            {"search_video_results_3": {"startTime": 200, "endTime": 210}},
        ]
    )
    assert Tapo.getLastRecording(tapo) == newest
    tapo.getRecordingsUTC.assert_called_once()


def test_no_recordings():
    assert Tapo.getLastRecording(camera()) is None


@pytest.mark.parametrize("age,searched", [(None, DAY), (60, 60), (7 * DAY, DAY)])
def test_search_period_uses_camera_clock(age, searched):
    tapo = camera(timeCorrection=3600)
    cameraTime = int(datetime.now().timestamp()) - 3600
    Tapo.getLastRecording(tapo, None if age is None else cameraTime - age)
    start, end = tapo.getRecordingsUTC.call_args.args
    assert end == pytest.approx(cameraTime, abs=5)
    assert end - start == pytest.approx(searched, abs=5)


def test_unknown_camera_time():
    tapo = camera(timeCorrection=False)
    with pytest.raises(Exception, match="camera time"):
        Tapo.getLastRecording(tapo)
    tapo.getRecordingsUTC.assert_not_called()
