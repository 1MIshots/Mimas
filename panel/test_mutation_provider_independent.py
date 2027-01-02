"""Independent inert HTTPS sender fixtures; no real API, credentials or mutants."""

from contextlib import contextmanager
import io
import os
import socket
import unittest
from unittest import mock

import mutation_provider as provider
import mutation_transport as transport
import test_mutation_transport as transport_fixtures


RUN = '/repos/fixture/project/actions/runs/51'
JOBS = RUN + '/attempts/3/jobs?per_page=100&page='
ARTIFACTS = RUN + '/artifacts?per_page=100&page='
ZIP = '/repos/fixture/project/actions/artifacts/201/zip'
HOST = 'artifacts.example.com'
TOKEN = 'synthetic_canary_do_not_send'
URL = 'https://' + HOST + '/opaque/archive.zip?signature=synthetic_secret'


class Reply:
    def __init__(self, status=200, data=b'{}', headers=None, hook=None):
        self.status = status
        self.headers = headers if headers is not None else [('Content-Type', 'application/json')]
        self.data = io.BytesIO(data)
        self.hook = hook
        self.calls = []
        self.closed = False

    def read(self, size, timeout):
        self.calls.append((size, timeout))
        if self.hook:
            self.hook()
        return self.data.read(size)


class Sender:
    def __init__(self, replies, hook=None):
        self.replies = list(replies)
        self.hook = hook
        self.calls = []

    @contextmanager
    def request(self, host, path, headers, timeout):
        self.calls.append((host, path, dict(headers), timeout))
        if self.hook:
            self.hook()
        reply = self.replies.pop(0)
        try:
            yield reply
        finally:
            reply.closed = True


def download(data=b'zip'):
    return [Reply(302, headers=[('Location', URL)]),
            Reply(data=data, headers=[('Content-Type', 'application/zip')])]


class IndependentProvider(unittest.TestCase):
    def make(self, replies, **options):
        sender = Sender(replies)
        value = provider.GitHubReadProvider('fixture/project', 51, 3,
                                          sender=sender, **options)
        return value, sender

    def read(self, value, path=RUN):
        with value.open_read(path) as stream:
            return stream.read()

    def refused(self, value, path=RUN):
        with self.assertRaises(provider.ProviderError) as caught:
            self.read(value, path)
        self.assertEqual(str(caught.exception), 'read-only provider request failed')
        self.assertNotIn(TOKEN, str(caught.exception))
        self.assertNotIn('synthetic_secret', str(caught.exception))

    def test_exact_repository_run_attempt_and_page_bound(self):
        paths = [RUN, JOBS+'1', JOBS+'100', ARTIFACTS+'1', ARTIFACTS+'100']
        value, sender = self.make([Reply() for _ in paths])
        for path in paths:
            self.assertEqual(self.read(value, path), b'{}')
        self.assertEqual([x[1] for x in sender.calls], paths)
        self.assertTrue(all(x[0] == 'api.github.com' for x in sender.calls))

    def test_noncanonical_path_never_reaches_sender(self):
        paths = [RUN+'/', RUN+'?x=1', RUN.replace('/51', '/52'),
                 JOBS.replace('/3/', '/4/')+'1', JOBS+'0', JOBS+'01', JOBS+'101',
                 ARTIFACTS+'1000', ARTIFACTS+'1&name=ignored',
                 ARTIFACTS+'1#fragment', ZIP+'?format=zip', ZIP.replace('/201/', '/0201/'),
                 ZIP.replace('/201/', '/0/'), 'https://api.github.com'+RUN,
                 '//api.github.com'+RUN, RUN+'\r\nAuthorization: '+TOKEN,
                 RUN.replace('fixture/project', 'other/project'), None]
        value, sender = self.make([])
        for path in paths:
            with self.subTest(path=path):
                self.refused(value, path)
        self.assertEqual(sender.calls, [])

    def test_falsey_explicit_sender_is_not_replaced_by_live_sender(self):
        class Falsey(Sender):
            def __bool__(self):return False
        sender=Falsey([Reply()])
        with mock.patch.object(socket,'create_connection',side_effect=AssertionError('network')):
            value=provider.GitHubReadProvider('fixture/project',51,3,sender=sender)
            self.assertEqual(self.read(value),b'{}')
        self.assertIs(value.sender,sender)
        self.assertEqual(len(sender.calls),1)

    def test_no_ambient_auth_proxy_or_cookies(self):
        value, sender = self.make([Reply()])
        with mock.patch.dict(os.environ, {'GH_TOKEN':TOKEN, 'GITHUB_TOKEN':TOKEN,
                             'HTTPS_PROXY':'http://proxy.invalid', 'HTTP_PROXY':'http://proxy.invalid'}), \
             mock.patch.object(socket, 'create_connection', side_effect=AssertionError('network')):
            self.assertEqual(self.read(value), b'{}')
        sent = sender.calls[0][2]
        self.assertNotIn('Authorization', sent)
        self.assertNotIn('Cookie', sent)
        self.assertNotIn(TOKEN, repr(sender.calls))

    def test_redirect_receives_no_api_credentials_or_cookies(self):
        replies = download()
        value, sender = self.make(replies, token=TOKEN, redirect_hosts=(HOST,))
        self.assertEqual(self.read(value, ZIP), b'zip')
        self.assertEqual(sender.calls[0][0:2], ('api.github.com', ZIP))
        self.assertEqual(sender.calls[0][2]['Authorization'], 'Bearer '+TOKEN)
        self.assertEqual(sender.calls[1][0:2], (HOST, '/opaque/archive.zip?signature=synthetic_secret'))
        self.assertEqual(set(sender.calls[1][2]), {'Accept','Accept-Encoding','User-Agent'})
        self.assertNotIn(TOKEN, repr(sender.calls[1]))
        self.assertTrue(all(reply.closed for reply in replies))

    def test_default_redirect_policy_is_deny(self):
        value, sender = self.make(download(), token=TOKEN)
        self.refused(value, ZIP)
        self.assertEqual(len(sender.calls), 1)

    def test_bad_redirect_urls_are_not_contacted(self):
        urls = ['http://'+HOST+'/x', 'https://'+HOST+':443/x',
                'https://'+HOST.upper()+'/x', 'https://'+HOST+'./x',
                'https://'+HOST+'.evil.com/x', 'https://evil'+HOST+'/x',
                'https://user@'+HOST+'/x', 'https://'+HOST+'/x#fragment',
                'https://127.0.0.1/x', 'https://[::1]/x', '//'+HOST+'/x',
                '/relative', 'https://'+HOST+'/a\\b', 'https://'+HOST+'/x\r\n'+TOKEN,
                'https://api.github.com'+ZIP, 'https://'+HOST, 'https://'+HOST+'/x '+TOKEN]
        for url in urls:
            with self.subTest(url=url):
                value, sender = self.make([Reply(302,headers=[('Location',url)])], redirect_hosts=(HOST,))
                self.refused(value, ZIP)
                self.assertEqual(len(sender.calls), 1)

    def test_metadata_redirect_is_not_followed(self):
        for path in [RUN, JOBS+'1', ARTIFACTS+'1']:
            with self.subTest(path=path):
                value, sender = self.make(download(), redirect_hosts=(HOST,))
                self.refused(value, path)
                self.assertEqual(len(sender.calls),1)

    def test_binary_requires_exact_one_redirect_and_success(self):
        for status in [200, 201, 301, 303, 307, 308, 401, 403, 404, 410, 429, 500, True]:
            with self.subTest(status=status):
                value, sender = self.make([Reply(status,headers=[('Location',URL)])], redirect_hosts=(HOST,))
                self.refused(value,ZIP)
                self.assertEqual(len(sender.calls),1)
        for status in [201,302,307,403,429,500,True]:
            with self.subTest(second_status=status):
                value, sender = self.make([Reply(302,headers=[('Location',URL)]),
                                          Reply(status,headers=[('Content-Type','application/zip'),('Location',URL)])],
                                         redirect_hosts=(HOST,))
                self.refused(value, ZIP)
                self.assertEqual(len(sender.calls),2)

    def test_metadata_requires_exact_200_no_location(self):
        for status in [201,204,301,302,401,403,410,429,500,True]:
            value, sender = self.make([Reply(status)])
            self.refused(value)
            self.assertEqual(len(sender.calls),1)
        value, _ = self.make([Reply(headers=[('Content-Type','application/json'),('Location',URL)])])
        self.refused(value)

    def test_response_headers_fail_closed_without_body_read(self):
        headers = [ [('Content-Type','application/json'),('content-type','application/json')],
                    [('Content-Type','application/json'),('X-Bad','\t'+TOKEN)],
                    [('Content-Type','application/json'),('Bad Name','ok')],
                    [('Content-Type','application/json'),('X-Long','a'*provider.MAX_HEADER_BYTES)],
                    [('Content-Type','application/json'),('Content-Encoding','gzip')],
                    [('Content-Type','text/html')],
                    [('Content-Type','application/json'),('Content-Length','01')],
                    [('Content-Type','application/json'),('Content-Length','-1')],
                    [('Content-Type','application/json'),('Content-Length',str(provider.MAX_RESPONSE_BYTES+1))] ]
        for pairs in headers:
            with self.subTest(headers=pairs):
                reply = Reply(headers=pairs)
                value, _ = self.make([reply])
                self.refused(value)
                self.assertEqual(reply.calls,[])
                self.assertTrue(reply.closed)

    def test_actual_body_size_and_length_checked_not_only_header(self):
        for length in ['1','3']:
            value,_=self.make([Reply(headers=[('Content-Type','application/json'),('Content-Length',length)])])
            self.refused(value)
        for size in [provider.MAX_RESPONSE_BYTES,provider.MAX_RESPONSE_BYTES+1]:
            reply=Reply(data=b'x'*size)
            value,_=self.make([reply])
            if size==provider.MAX_RESPONSE_BYTES:
                self.assertEqual(len(self.read(value)),size)
            else:
                self.refused(value)
            self.assertTrue(all(0 < n <= provider.READ_CHUNK for n,_ in reply.calls))
            self.assertTrue(reply.closed)

    def test_provider_rejects_nonbinary_or_oversized_sender_chunk(self):
        for chunk in ['body', bytearray(b'body'), b'x'*(provider.READ_CHUNK+1)]:
            value,_=self.make([Reply()])
            value.sender.replies[0].read=lambda size, timeout, chunk=chunk:chunk
            self.refused(value)

    def test_deadline_shared_across_redirect_and_reads(self):
        now=[0.0]
        value,sender=self.make(download(), redirect_hosts=(HOST,), timeout=3)
        value._clock=lambda:now[0]
        original=sender.request
        @contextmanager
        def request(*args):
            now[0]+=1.0
            with original(*args) as reply:
                yield reply
        sender.request=request
        self.assertEqual(self.read(value, ZIP), b'zip')
        self.assertEqual([x[3] for x in sender.calls],[3,2])
        self.assertLessEqual(sender.calls[1][3],sender.calls[0][3])

    def test_late_sender_and_read_fail_sanitized_and_close(self):
        for phase in ['open','read']:
            now=[0.0]
            reply=Reply(hook=(lambda:now.__setitem__(0,4)) if phase=='read' else None)
            value,sender=self.make([reply], timeout=3)
            value._clock=lambda:now[0]
            if phase=='open':sender.hook=lambda:now.__setitem__(0,4)
            self.refused(value)
            self.assertTrue(reply.closed)

    def test_configuration_rejects_invalid_ids_and_unsafe_token(self):
        configs=[{'run_id':True}, {'run_id':0}, {'run_attempt':'3'}, {'run_attempt':0},
                 {'timeout':True},{'timeout':float('nan')},{'timeout':31},
                 {'token':'bad\r\nCookie: '+TOKEN}, {'token':''},
                 {'redirect_hosts':['*.example.com']},{'redirect_hosts':['api.github.com']},
                 {'redirect_hosts':['127.0.0.1']},{'redirect_hosts':['artifacts.local']},
                 {'repository':'fixture/../other'}]
        for changes in configs:
            opts=dict(repository='fixture/project',run_id=51,run_attempt=3)
            opts.update(changes)
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                provider.GitHubReadProvider(**opts)

    def test_raw_sender_error_does_not_escape(self):
        value,sender=self.make([])
        sender.hook=lambda:(_ for _ in ()).throw(RuntimeError(URL+' '+TOKEN))
        self.refused(value)

    def test_consumer_error_is_not_misclassified(self):
        value,_=self.make([Reply()])
        with self.assertRaisesRegex(RuntimeError,'consumer fixture'):
            with value.open_read(RUN):
                raise RuntimeError('consumer fixture')

    def test_native_sender_uses_direct_get_tls_and_closes(self):
        response=mock.MagicMock()
        response.status=200
        response.getheaders.return_value=[('Content-Type','application/json')]
        response.__enter__.return_value=response
        response.read1.side_effect=[b'{}',b'']
        connection=mock.MagicMock()
        connection.getresponse.return_value=response
        with mock.patch.object(provider.ssl,'create_default_context', return_value='tls-context'), \
             mock.patch.object(provider.http.client,'HTTPSConnection',return_value=connection) as constructor:
            value=provider.GitHubReadProvider('fixture/project',51,3)
            self.assertEqual(self.read(value), b'{}')
        constructor.assert_called_once()
        self.assertEqual(constructor.call_args.args, ('api.github.com',443))
        self.assertEqual(constructor.call_args.kwargs['context'],'tls-context')
        self.assertEqual(connection.request.call_args.args,('GET',RUN))
        self.assertNotIn('Authorization',connection.request.call_args.kwargs['headers'])
        connection.close.assert_called_once()
        self.assertTrue(response.read1.called)


    def test_native_response_uses_retained_socket_after_connection_close_header(self):
        sock=mock.Mock()
        connection=mock.Mock(sock=None)
        raw=mock.Mock()
        raw._sock=sock
        response=mock.Mock(status=200,fp=mock.Mock(raw=raw))
        response.getheaders.return_value=[]
        response.read1.return_value=b'body'
        wrapped=provider._Response(connection,response)
        self.assertEqual(wrapped.read(12,1.25), b'body')
        sock.settimeout.assert_called_once_with(1.25)
        response.read1.assert_called_once_with(12)

    def test_native_header_failure_still_closes_and_redacts(self):
        connection=mock.MagicMock()
        connection.getresponse.side_effect=RuntimeError(URL+' '+TOKEN)
        with mock.patch.object(provider.ssl,'create_default_context', return_value='tls-context'), \
             mock.patch.object(provider.http.client,'HTTPSConnection',return_value=connection):
            value=provider.GitHubReadProvider('fixture/project',51,3,token=TOKEN)
            self.refused(value)
        connection.close.assert_called_once()


class ProviderCollectorEntry(unittest.TestCase):
    """Use existing tiny Git fixture, but do not inherit/repeat its test suite."""
    def setUp(self):
        self.fixture=transport_fixtures.Bounded()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)

    def integrate(self, mutate_snapshot=False):
        fixture=self.fixture
        class CollectorSender:
            def __init__(self):self.calls=[]; self.snapshots=0
            @contextmanager
            def request(self,host,path,headers,timeout):
                self.calls.append((host,path,headers.copy()))
                if host==provider.API_HOST:
                    if path==RUN:
                        self.snapshots+=1
                        raw=fixture.provider.values[path]
                        if mutate_snapshot and self.snapshots==2:
                            raw=raw.replace(b'"run_attempt": 3',b'"run_attempt": 4')
                        reply=Reply(data=raw)
                    elif '/artifacts/' in path and path.endswith('/zip'):
                        reply=Reply(302,headers=[('Location','https://'+HOST+path+'?signature=synthetic_secret')])
                    else:reply=Reply(data=fixture.provider.values[path])
                else:
                    raw=fixture.provider.values[path.split('?',1)[0]]
                    reply=Reply(data=raw,headers=[('Content-Type','application/zip')])
                try:yield reply
                finally:reply.closed=True
        sender=CollectorSender()
        value=provider.GitHubReadProvider('fixture/project',51,3,token=TOKEN,redirect_hosts=(HOST,),sender=sender)
        return sender,value

    def test_verified_collector_uses_provider_and_keeps_exact_groups(self):
        sender,value=self.integrate()
        f=self.fixture
        with mock.patch.object(socket,'create_connection',side_effect=AssertionError('network')):
            result=transport.collect(f.root,f.context,f.planner,value,max_groups=2)
        self.assertTrue(result['audit']['complete'])
        self.assertEqual(len(sender.calls),8)
        self.assertEqual(sender.snapshots,2)
        self.assertTrue(all(TOKEN not in repr(call[2]) for call in sender.calls if call[0]==HOST))
        self.assertEqual(result['plan'],f.plan)

    def test_changed_post_snapshot_not_hidden_by_successful_downloads(self):
        sender,value=self.integrate(mutate_snapshot=True)
        f=self.fixture
        with self.assertRaisesRegex(ValueError,'bounded collection failed'):
            transport.collect(f.root,f.context,f.planner,value,max_groups=2)
        self.assertEqual(sender.snapshots,2)
