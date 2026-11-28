"""
Transport retry gaps closed after 4.1.0.

- A response that breaks partway through its body (``ChunkedEncodingError``) is
  retried within the same retry budget as connection errors and timeouts.
- ``ContentDecodingError`` is deliberately NOT retried.
- A 401 clears the cached token, mints a new one and resends once. The re-mint
  does not spend the retry budget, never loops, and a failure of the new token
  exchange is raised as itself rather than as the original 401.
- The backoff cap is a constructor argument (``max_backoff``), default 2.0.

The token tests patch ``requests.post`` (the token exchange) and
``requests.request`` (the API) separately, so the real token cache runs.
"""

import socket
import struct
import threading
from unittest.mock import Mock, patch

import pytest
import requests

from apple_search_ads import AppleSearchAdsClient
from apple_search_ads.client import _RetryBudget

RESET_MESSAGE = (
    "('Connection broken: ConnectionResetError(54, 'Connection reset by peer')', "
    "ConnectionResetError(54, 'Connection reset by peer'))"
)


def make_client(**kwargs):
    client = AppleSearchAdsClient(
        client_id="test_client_id",
        team_id="test_team_id",
        key_id="test_key_id",
        private_key_content="test_key",
        **kwargs,
    )
    client.org_id = "123"
    return client


def ok_response(payload=None):
    resp = Mock(status_code=200)
    resp.json.return_value = payload if payload is not None else {"data": "ok"}
    return resp


def error_response(status):
    resp = Mock(status_code=status)
    resp.raise_for_status.side_effect = requests.exceptions.HTTPError(
        f"{status} Error", response=resp
    )
    return resp


def token_response(token):
    resp = Mock(status_code=200)
    resp.json.return_value = {"access_token": token}
    return resp


def bearer(call):
    return call.kwargs["headers"]["Authorization"]


@pytest.fixture
def no_sleep():
    with patch.object(AppleSearchAdsClient, "_retry_sleep") as sleep:
        yield sleep


@pytest.fixture
def secret():
    with patch.object(AppleSearchAdsClient, "_generate_client_secret", return_value="jwt"):
        yield


# --- ChunkedEncodingError ---------------------------------------------------------


class TestChunkedEncodingRetry:
    @patch("requests.request")
    def test_broken_body_is_retried_then_succeeds(self, mock_request, no_sleep):
        client = make_client()
        mock_request.side_effect = [
            requests.exceptions.ChunkedEncodingError(RESET_MESSAGE),
            ok_response(),
        ]

        with patch.object(client, "_get_headers", return_value={}):
            assert client._make_request("https://test.url") == {"data": "ok"}

        assert mock_request.call_count == 2
        no_sleep.assert_called_once_with(1.0)

    @patch("requests.request")
    def test_broken_body_spends_the_same_budget(self, mock_request, no_sleep):
        """Default budget 2 → 3 attempts, then the ChunkedEncodingError itself is raised."""
        client = make_client()
        mock_request.side_effect = requests.exceptions.ChunkedEncodingError(RESET_MESSAGE)

        with patch.object(client, "_get_headers", return_value={}):
            with pytest.raises(requests.exceptions.ChunkedEncodingError):
                client._make_request("https://test.url")

        assert mock_request.call_count == 3
        assert [c.args[0] for c in no_sleep.call_args_list] == [1.0, 2.0]

    @patch("requests.request")
    def test_broken_body_shares_the_paged_budget(self, mock_request, no_sleep):
        """A broken body and a timeout draw on one budget across a paged fetch."""
        client = make_client()

        page1 = ok_response(
            {
                "result": {"rows": [{"metadata": {"id": i}} for i in range(1000)]},
                "pagination": {"offset": 0, "pageSize": 1000, "totalCount": 1500},
            }
        )
        mock_request.side_effect = [
            requests.exceptions.ChunkedEncodingError(RESET_MESSAGE),
            requests.exceptions.ReadTimeout("slow"),
            page1,
            requests.exceptions.ChunkedEncodingError(RESET_MESSAGE),
        ]

        with patch.object(client, "_get_headers", return_value={}):
            with pytest.raises(requests.exceptions.ChunkedEncodingError):
                client.get_campaign_report_raw("2024-01-01", "2024-01-31")

        assert mock_request.call_count == 4

    @patch("requests.request")
    def test_content_decoding_error_is_not_retried(self, mock_request, no_sleep):
        """A body that arrived whole but won't decompress is the server's bytes, not
        the network's (TLS rules out silent corruption); resending gets the same."""
        client = make_client()
        mock_request.side_effect = requests.exceptions.ContentDecodingError("bad gzip")

        with patch.object(client, "_get_headers", return_value={}):
            with pytest.raises(requests.exceptions.ContentDecodingError):
                client._make_request("https://test.url")

        assert mock_request.call_count == 1
        no_sleep.assert_not_called()


def _serve(responses):
    """Serve one scripted reply per connection on a local socket.

    "reset" sends headers and part of the body, then closes with an RST
    (SO_LINGER 0), the way a sleeping Mac's dropped connection looks to requests.
    """
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(len(responses))
    body = b'{"data": "ok"}'

    def run():
        for kind in responses:
            conn, _ = server.accept()
            conn.recv(65536)
            if kind == "reset":
                conn.sendall(
                    b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                    b"Content-Length: 1000\r\n\r\n" + body[:5]
                )
                conn.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
            else:
                conn.sendall(
                    b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                    b"Content-Length: " + str(len(body)).encode() + b"\r\n"
                    b"Connection: close\r\n\r\n" + body
                )
            conn.close()
        server.close()

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return server.getsockname()[1], thread


class TestBrokenBodyOnARealSocket:
    """The mocks above assume a mid-body reset surfaces as ChunkedEncodingError.
    This checks that assumption against the real requests/urllib3 stack."""

    def test_reset_mid_body_raises_chunked_encoding_error(self):
        port, thread = _serve(["reset"])
        with pytest.raises(requests.exceptions.ChunkedEncodingError):
            requests.get(f"http://127.0.0.1:{port}/", timeout=5)
        thread.join(5)

    def test_reset_mid_body_is_retried_by_the_client(self, no_sleep):
        port, thread = _serve(["reset", "ok"])
        client = make_client()

        with patch.object(client, "_get_headers", return_value={}):
            assert client._make_request(f"http://127.0.0.1:{port}/") == {"data": "ok"}

        thread.join(5)
        no_sleep.assert_called_once_with(1.0)


# --- 401 re-mint ------------------------------------------------------------------


class TestUnauthorizedRemint:
    @patch("requests.post")
    @patch("requests.request")
    def test_401_remints_and_resends_once(self, mock_request, mock_post, secret, no_sleep):
        client = make_client()
        mock_post.side_effect = [token_response("tok1"), token_response("tok2")]
        mock_request.side_effect = [error_response(401), ok_response()]

        assert client._make_request("https://test.url") == {"data": "ok"}

        assert mock_post.call_count == 2
        assert [bearer(c) for c in mock_request.call_args_list] == [
            "Bearer tok1",
            "Bearer tok2",
        ]
        assert client._token == "tok2"
        no_sleep.assert_not_called()

    @patch("requests.post")
    @patch("requests.request")
    def test_401_on_the_resend_is_raised_without_looping(
        self, mock_request, mock_post, secret, no_sleep
    ):
        client = make_client()
        mock_post.side_effect = [token_response(f"tok{i}") for i in range(1, 5)]
        # Spare 401s: a looping re-mint would consume them.
        mock_request.side_effect = [error_response(401) for _ in range(4)]

        with pytest.raises(requests.exceptions.HTTPError) as excinfo:
            client._make_request("https://test.url")

        assert excinfo.value.response.status_code == 401
        assert mock_request.call_count == 2
        assert mock_post.call_count == 2
        no_sleep.assert_not_called()

    @patch("requests.post")
    @patch("requests.request")
    def test_remint_does_not_spend_the_retry_budget(
        self, mock_request, mock_post, secret, no_sleep
    ):
        """retries=0 still re-mints: the re-mint is not a transient retry."""
        client = make_client(retries=0)
        mock_post.side_effect = [token_response("tok1"), token_response("tok2")]
        mock_request.side_effect = [error_response(401), ok_response()]

        assert client._make_request("https://test.url") == {"data": "ok"}
        assert mock_request.call_count == 2

    @patch("requests.post")
    @patch("requests.request")
    def test_full_budget_remains_after_a_remint(self, mock_request, mock_post, secret, no_sleep):
        client = make_client()
        mock_post.side_effect = [token_response("tok1"), token_response("tok2")]
        mock_request.side_effect = [
            error_response(401),
            requests.exceptions.ConnectTimeout("blip"),
            requests.exceptions.ChunkedEncodingError(RESET_MESSAGE),
            ok_response(),
        ]
        budget = _RetryBudget(2)

        assert client._make_request("https://test.url", retry_budget=budget) == {"data": "ok"}
        assert budget.remaining == 0
        assert mock_request.call_count == 4

    @patch("requests.post")
    @patch("requests.request")
    def test_remint_exchange_failure_is_raised_as_itself(
        self, mock_request, mock_post, secret, no_sleep
    ):
        """The token endpoint's 400 propagates, not the API's original 401."""
        client = make_client()
        mock_post.side_effect = [token_response("tok1"), error_response(400)]
        mock_request.side_effect = [error_response(401), ok_response()]

        with pytest.raises(requests.exceptions.HTTPError) as excinfo:
            client._make_request("https://test.url")

        assert excinfo.value.response.status_code == 400
        assert mock_request.call_count == 1
        no_sleep.assert_not_called()

    @patch("requests.post")
    @patch("requests.request")
    def test_remint_exchange_401_is_raised_as_itself_not_reminted(
        self, mock_request, mock_post, secret, no_sleep
    ):
        """A 401 from the token endpoint is not an API 401: no second re-mint."""
        client = make_client()
        token_401 = error_response(401)
        mock_post.side_effect = [token_response("tok1"), token_401, token_response("tok3")]
        mock_request.side_effect = [error_response(401), ok_response()]

        with pytest.raises(requests.exceptions.HTTPError) as excinfo:
            client._make_request("https://test.url")

        assert excinfo.value.response is token_401
        assert mock_post.call_count == 2
        assert mock_request.call_count == 1

    @patch("requests.post")
    @patch("requests.request")
    def test_first_mint_401_is_not_treated_as_an_api_401(
        self, mock_request, mock_post, secret, no_sleep
    ):
        client = make_client()
        token_401 = error_response(401)
        mock_post.side_effect = [token_401, token_response("tok2")]

        with pytest.raises(requests.exceptions.HTTPError) as excinfo:
            client._make_request("https://test.url")

        assert excinfo.value.response is token_401
        assert mock_post.call_count == 1
        mock_request.assert_not_called()

    @patch("requests.post")
    @patch("requests.request")
    def test_subclass_token_error_type_propagates(self, mock_request, mock_post, secret, no_sleep):
        """A caller that wraps exchange failures in its own type (as bickster-hq's
        AsaReportClient does with TokenExchangeError) still sees that type."""

        class TokenExchangeError(requests.HTTPError):
            pass

        class WrappingClient(AppleSearchAdsClient):
            def _get_access_token(self) -> str:
                try:
                    return super()._get_access_token()
                except requests.HTTPError as exc:
                    raise TokenExchangeError(str(exc), response=exc.response) from exc

        client = WrappingClient(client_id="c", team_id="t", key_id="k", private_key_content="key")
        client.org_id = "123"
        mock_post.side_effect = [token_response("tok1"), error_response(400)]
        mock_request.side_effect = [error_response(401), ok_response()]

        with pytest.raises(TokenExchangeError) as excinfo:
            client._make_request("https://test.url")

        assert excinfo.value.response.status_code == 400

    @patch("requests.post")
    @patch("requests.request")
    def test_transient_remint_failure_uses_the_budget(
        self, mock_request, mock_post, secret, no_sleep
    ):
        """A dropped connection during the new exchange is a transient failure like any
        other: retried within the budget, and raised as itself once it runs out."""
        client = make_client()
        mock_post.side_effect = [
            token_response("tok1"),
            requests.exceptions.ConnectionError("reset"),
            token_response("tok2"),
        ]
        mock_request.side_effect = [error_response(401), ok_response()]

        assert client._make_request("https://test.url") == {"data": "ok"}
        assert bearer(mock_request.call_args_list[1]) == "Bearer tok2"
        no_sleep.assert_called_once_with(1.0)

    @patch("requests.post")
    @patch("requests.request")
    def test_transient_remint_failure_with_no_budget_raises_itself(
        self, mock_request, mock_post, secret, no_sleep
    ):
        client = make_client(retries=0)
        mock_post.side_effect = [
            token_response("tok1"),
            requests.exceptions.ConnectionError("reset"),
        ]
        mock_request.side_effect = [error_response(401), ok_response()]

        with pytest.raises(requests.exceptions.ConnectionError):
            client._make_request("https://test.url")

    @patch("requests.post")
    @patch("requests.request")
    def test_403_is_not_reminted(self, mock_request, mock_post, secret, no_sleep):
        client = make_client()
        mock_post.side_effect = [token_response("tok1"), token_response("tok2")]
        mock_request.side_effect = [error_response(403), ok_response()]

        with pytest.raises(requests.exceptions.HTTPError):
            client._make_request("https://test.url")

        assert mock_post.call_count == 1
        assert mock_request.call_count == 1

    @patch("requests.post")
    @patch("requests.request")
    def test_token_expiring_mid_paged_fetch(self, mock_request, mock_post, secret, no_sleep):
        """The failing runs died at the ad group / keyword grains after long runs:
        a 401 on a later page re-mints and the fetch completes."""
        client = make_client()
        mock_post.side_effect = [token_response("tok1"), token_response("tok2")]

        def page(offset, count):
            return ok_response(
                {
                    "result": {"rows": [{"metadata": {"id": offset + i}} for i in range(count)]},
                    "pagination": {"offset": offset, "pageSize": 1000, "totalCount": 1500},
                }
            )

        mock_request.side_effect = [page(0, 1000), error_response(401), page(1000, 500)]

        rows = client.get_campaign_report_raw("2024-01-01", "2024-01-31")

        assert len(rows) == 1500
        assert [bearer(c) for c in mock_request.call_args_list] == [
            "Bearer tok1",
            "Bearer tok1",
            "Bearer tok2",
        ]


# --- configurable backoff cap -----------------------------------------------------


class TestBackoffCap:
    def test_default_cap_is_two_seconds(self):
        assert make_client().max_backoff == 2.0

    @patch("requests.request")
    def test_lower_cap(self, mock_request, no_sleep):
        client = make_client(max_backoff=0.5)
        mock_request.side_effect = requests.exceptions.ConnectTimeout("down")

        with patch.object(client, "_get_headers", return_value={}):
            with pytest.raises(requests.exceptions.ConnectTimeout):
                client._make_request("https://test.url")

        assert [c.args[0] for c in no_sleep.call_args_list] == [0.5, 0.5]

    @patch("requests.request")
    def test_higher_cap_lets_backoff_keep_doubling(self, mock_request, no_sleep):
        client = make_client(retries=4, max_backoff=10.0)
        mock_request.side_effect = requests.exceptions.ConnectTimeout("down")

        with patch.object(client, "_get_headers", return_value={}):
            with pytest.raises(requests.exceptions.ConnectTimeout):
                client._make_request("https://test.url")

        assert [c.args[0] for c in no_sleep.call_args_list] == [1.0, 2.0, 4.0, 8.0]

    def test_negative_cap_is_rejected(self):
        with pytest.raises(ValueError):
            make_client(max_backoff=-1.0)
