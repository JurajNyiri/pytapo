import re
from unittest.mock import Mock

import pytest

from pytapo import ERROR_CODES, Tapo

ROW = {"startTime": 100, "endTime": 110, "alarm_type": 6}


def response(rows):
    search = {"search_face_detection_video_result": rows}
    return {"playback": {"action_search_face_detection_video": search}}


def test_search_face_videos():
    camera = Mock()
    camera.getUserID.return_value = 7
    camera.executeFunction.return_value = response([ROW])
    assert Tapo.searchFaceDetectionVideos(camera, 42, 100, 200) == [ROW]
    camera.executeFunction.assert_called_once_with(
        "doSearchFaceDetectionVideo",
        {
            "playback": {
                "action_search_face_detection_video": {
                    "face_id": 42,
                    "start_time": 100,
                    "end_time": 200,
                    "start_index": 0,
                    "end_index": 19,
                    "id": 7,
                }
            }
        },
    )


@pytest.mark.parametrize("code", ["-71103", "-71105"])
def test_expired_user_id_is_renewed_once(code):
    camera = Mock()
    camera.executeFunction.side_effect = Exception(ERROR_CODES[code])
    camera.searchFaceDetectionVideos.return_value = [ROW]
    assert Tapo.searchFaceDetectionVideos(camera, 42, 100, 200) == [ROW]
    camera.getUserID.assert_called_with(True)
    camera.searchFaceDetectionVideos.assert_called_once_with(42, 100, 200, 0, 19, True)


@pytest.mark.parametrize("retry,message", [(True, ERROR_CODES["-71103"]), (False, "x")])
def test_other_errors_are_raised(retry, message):
    camera = Mock()
    camera.executeFunction.side_effect = Exception(message)
    with pytest.raises(Exception, match=re.escape(message)):
        Tapo.searchFaceDetectionVideos(camera, 42, 100, 200, retry=retry)
    camera.searchFaceDetectionVideos.assert_not_called()


def test_face_configs():
    camera = Mock()
    camera.executeFunction.return_value = {"face_detection": {"detection": {"a": 1}}}
    assert Tapo.getFaceDetectionConfig(camera) == {"a": 1}
    camera.executeFunction.assert_called_with(
        "getFaceDetectionConfig", {"face_detection": {"name": ["detection"]}}
    )
    camera.executeFunction.return_value = {"face_detection": {"notify_list": {"b": 2}}}
    assert Tapo.getFaceNotificationConfig(camera) == {"b": 2}
    camera.executeFunction.assert_called_with(
        "getFaceNotificationConfig", {"face_detection": {"notify_list": {}}}
    )
