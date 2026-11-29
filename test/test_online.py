import pytest
import requests
from huggingface_hub.utils import HfHubHTTPError

from skpick import online
from skpick.online import _is_transient_upload_error, _upload_with_retries


def _http_error(status_code: int) -> HfHubHTTPError:
    response = requests.Response()
    response.status_code = status_code
    return HfHubHTTPError(f'HTTP {status_code}', response=response)


@pytest.fixture()
def no_wait(mocker):
    mocker.patch.object(online.time, 'sleep')
    return mocker.patch.object(online, 'reset_sessions')


@pytest.mark.unittest
class TestOnline:
    def test_is_transient_upload_error(self):
        assert _is_transient_upload_error(requests.exceptions.ConnectionError('closed'))
        assert _is_transient_upload_error(requests.exceptions.ReadTimeout('slow'))
        assert _is_transient_upload_error(_http_error(502))
        assert not _is_transient_upload_error(_http_error(404))
        assert not _is_transient_upload_error(_http_error(401))
        assert not _is_transient_upload_error(ValueError('bad'))

    def test_upload_succeeds_once(self, no_wait):
        calls = []
        assert _upload_with_retries(lambda: calls.append(1) or 'done', desc='x') == 'done'
        assert len(calls) == 1
        assert no_wait.call_count == 1

    def test_upload_retries_on_connection_error_with_a_fresh_session(self, no_wait):
        calls = []

        def _upload():
            calls.append(1)
            if len(calls) < 3:
                raise requests.exceptions.ConnectionError('Remote end closed connection without response')
            return 'done'

        assert _upload_with_retries(_upload, desc='x') == 'done'
        assert len(calls) == 3
        # a new session must be started before every attempt
        assert no_wait.call_count == 3

    def test_upload_retries_on_server_error(self, no_wait):
        calls = []

        def _upload():
            calls.append(1)
            if len(calls) < 2:
                raise _http_error(503)

        _upload_with_retries(_upload, desc='x')
        assert len(calls) == 2

    def test_upload_does_not_retry_client_error(self, no_wait):
        calls = []

        def _upload():
            calls.append(1)
            raise _http_error(403)

        with pytest.raises(HfHubHTTPError):
            _upload_with_retries(_upload, desc='x')
        assert len(calls) == 1

    def test_upload_raises_after_all_retries(self, no_wait):
        calls = []

        def _upload():
            calls.append(1)
            raise requests.exceptions.ConnectionError('closed')

        with pytest.raises(requests.exceptions.ConnectionError):
            _upload_with_retries(_upload, desc='x', max_retries=3)
        assert len(calls) == 3
