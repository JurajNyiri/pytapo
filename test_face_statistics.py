from unittest.mock import Mock

import pytest

from pytapo import Tapo


def test_gallery_metadata():
    camera = Mock()
    gallery = {"total_num": 1, "faces_infos": [{"face_id": 42, "name": "Example"}]}
    camera.executeFunction.return_value = {
        "face_detection": {"search_faces_info_result": gallery}
    }
    assert Tapo.searchFacesInfo(camera) == gallery
    camera.executeFunction.assert_called_once_with(
        "searchFacesInfo",
        {
            "face_detection": {
                "search_faces_info": {
                    "update_time": 0,
                    "strategy": "select",
                    "face_id": [],
                    "tag": [],
                    "trans_limit": 50,
                    "sort_by": "fresh_time",
                }
            }
        },
    )


def test_statistics_skip_hours_repeated_under_next_day():
    camera = Mock()
    first = {"time_hour": 47, "statistics": [{"times": 2}]}
    second = {"time_hour": 48, "statistics": [{"times": 1}]}
    days = [
        {"utc_day": 1, "data_per_hour": [first]},
        {"utc_day": 2, "data_per_hour": [first, second]},
    ]
    rows = [{"face_id": 42, "appearance_results": days}]
    camera.executeFunction.return_value = {
        "face_detection": {"get_fd_statistic_results": {"fd_statistics": rows}}
    }
    result = Tapo.getFaceDetectionStatistics(camera, [42], 1, 2)
    method, params = camera.executeFunction.call_args.args
    assert method == "getFaceDetectionStatistics"
    assert params["face_detection"]["get_face_detection_statistics"] == {
        "get_inactive_data": False,
        "last_face_id": 0,
        "last_utc_day": 0,
        "start_utc_day": 1,
        "end_utc_day": 2,
        "search_faces": [{"face_id": 42, "serial_num_array": "AAAAAA=="}],
    }
    assert [d["data_per_hour"] for d in result[0]["appearance_results"]] == [
        [first],
        [second],
    ]


def test_empty_selection_and_invalid_ranges_do_not_contact_camera():
    camera = Mock()
    assert Tapo.getFaceDetectionStatistics(camera, [], 1, 1) == []
    for end in (0, 32):
        with pytest.raises(ValueError):
            Tapo.getFaceDetectionStatistics(camera, [42], 1, end)
    camera.executeFunction.assert_not_called()
