import io,json,socket,unittest
from urllib.error import HTTPError
from retry import GitHubRateLimit, GitHubRepositoryQuota, HTTPFailure
from unittest.mock import patch,MagicMock
from live_http import HTTP,Hold
from public_media_transport import PublicDNS,ProxyPinnedHTTPS,media_transport

class Response(io.BytesIO):
    def __enter__(self):return self
    def __exit__(self,*_):self.close()
class Tests(unittest.TestCase):
    def test_github_size_quota_requires_exact_direct_403(self):
        for status, message, expected in (
            (403, 'Repository is above its size quota', GitHubRepositoryQuota),
            (403, 'Repository is above its size quota today', HTTPFailure),
            (500, 'Repository is above its size quota', HTTPFailure),
        ):
            with self.subTest(status=status, message=message):
                transport = HTTP('https://api.github.com', {})
                error = HTTPError('https://api.github.com/private', status, 'denied', {},
                                  Response(json.dumps({'message': message}).encode()))
                transport.opener.open = MagicMock(side_effect=error)
                with self.assertRaises(expected) as caught:
                    transport.request('PUT', '/test', {})
                self.assertEqual(type(caught.exception), expected)
                self.assertNotIn(message, repr(caught.exception))
                self.assertEqual(transport.opener.open.call_count, 1)

    def test_multipart_is_bound_to_notion_and_preserves_bytes(self):
        h=HTTP('https://api.notion.com',{'Authorization':'Bearer synthetic'})
        h.opener.open=MagicMock(return_value=Response(b'{"status":"uploaded"}'))
        h.send_file('abc-def','asset.bin','application/octet-stream',b'\x00\xff',2)
        req=h.opener.open.call_args[0][0]
        self.assertEqual(req.full_url,'https://api.notion.com/v1/file_uploads/abc-def/send')
        self.assertIn(b'\x00\xff',req.data);self.assertIn(b'name="part_number"',req.data)
    def test_github_rate_evidence_and_cooldown_across_methods(self):
        for headers, message, expected in [
            ({'X-RateLimit-Remaining': '0', 'X-RateLimit-Reset': '152'}, 'denied', 52),
            ({'Retry-After': '7'}, 'denied', 7),
            ({}, 'You have exceeded a secondary rate limit.', 60),
            ({}, 'Resource not accessible by integration', None),
        ]:
            with self.subTest(headers=headers, message=message):
                transport = HTTP('https://api.github.com', {})
                body = io.BytesIO(json.dumps({'message': message}).encode())
                error = HTTPError('https://api.github.com/test', 403, 'Forbidden', headers, body)
                transport.opener.open = MagicMock(side_effect=[error, Response(b'{}')])
                with patch('live_http.time.time', return_value=100), patch('live_http.time.monotonic', return_value=5), patch('live_http.time.sleep') as sleep:
                    with self.assertRaises(HTTPFailure) as caught:
                        transport.request('PUT', '/test', {})
                    self.assertEqual(isinstance(caught.exception, GitHubRateLimit), expected is not None)
                    transport.request('GET', '/test')
                if expected is None:
                    sleep.assert_not_called()
                else:
                    sleep.assert_called_once_with(expected)
                self.assertNotIn(message, str(caught.exception))

    def test_long_github_limit_defers_followup_without_network_contact(self):
        transport = HTTP('https://api.github.com', {})
        error = HTTPError('https://api.github.com/test', 429, '', {'Retry-After':'1000'}, Response(b''))
        transport.opener.open = MagicMock(side_effect=error)
        with patch('live_http.time.monotonic', return_value=1), patch('live_http.time.sleep') as sleep:
            for method in ('PUT', 'GET'):
                with self.assertRaises(GitHubRateLimit):
                    transport.request(method, '/test')
        self.assertEqual(transport.opener.open.call_count, 1)
        sleep.assert_not_called()

    def test_bad_upload_filename_never_requests(self):
        h=HTTP('https://api.notion.com',{})
        with self.assertRaises(Hold):h.send_file('abc','x\r\nAuthorization: injected','text/plain',b'x')
        with self.assertRaises(Hold):HTTP('https://api.github.com',{}).send_file('abc','x','text/plain',b'x')
    def test_public_dns_never_accepts_private_addresses(self):
        opener=MagicMock();opener.open.return_value=Response(json.dumps({'Status':0,'Answer':[{'type':1,'data':'127.0.0.1'}]}).encode())
        with patch('urllib.request.build_opener',return_value=opener):
            with self.assertRaises(Hold):PublicDNS()('cdn.example.test',443)
    def test_public_dns_keeps_actual_ip(self):
        opener=MagicMock();opener.open.return_value=Response(json.dumps({'Status':0,'Answer':[{'type':1,'data':'8.8.8.8'}]}).encode())
        with patch('urllib.request.build_opener',return_value=opener):self.assertEqual(PublicDNS()('cdn.example.test',443)[0][4],('8.8.8.8',443))
    def test_proxy_connect_pins_public_ip_and_original_certificate(self):
        c=ProxyPinnedHTTPS('cdn.example.test','8.8.8.8',10,('127.0.0.1',7890));c._context=MagicMock();c._tunnel=MagicMock()
        with patch.object(socket,'create_connection',return_value=MagicMock()) as connect:c.connect()
        self.assertEqual(c._tunnel_host,'8.8.8.8');self.assertEqual(c._context.wrap_socket.call_args.kwargs['server_hostname'],'cdn.example.test')
        self.assertEqual(connect.call_args[0][0],('127.0.0.1',7890))
    def test_untrusted_proxy_is_rejected(self):
        with patch('urllib.request.getproxies',return_value={'https':'http://untrusted.example:8080'}):
            with self.assertRaises(Hold):media_transport(['cdn.example.test'],use_local_proxy=True)
