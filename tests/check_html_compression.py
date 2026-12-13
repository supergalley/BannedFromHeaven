#!/usr/bin/env python3
"""Opt-in compression audit; production routes/configuration are never changed.

Run on the Docker host: python3 tests/check_html_compression.py
Uses the existing Traefik executable as a separate, short-lived process on an
unpublished private Docker port. Fixture data and CSRF checks use an in-memory
copy of SQLite. No real users are logged in and no production POSTs are sent.
"""
import base64
import gzip
import hashlib
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import statistics
import subprocess
import threading
import time
import unittest
import urllib.request

APP_CHECK = r'''
import os, sqlite3, re, json, base64, gzip
real=sqlite3.connect
source=real('file:/data/jokes.db?mode=ro',uri=True)
def clone(*args,**kwargs):
    connection=real(':memory:',check_same_thread=False)
    source.backup(connection)
    return connection
sqlite3.connect=clone
sqlite3.dbapi2.connect=clone
os.makedirs=lambda *args,**kwargs:None
from app import app
from flask import jsonify, session
app.config.update(TESTING=True,PUSH_WORKER_DISABLED=True,CSRF_ENABLED=True)
@app.route('/_compression_audit/csrf',methods=['POST'])
def echo(): return jsonify(ok=True)
base='https://bannedfromheaven.com'
client=app.test_client()
first=client.get('/memes?range=today&sort=newest',base_url=base)
second=client.get('/memes?range=today&sort=newest',base_url=base)
pattern=rb'<meta name="csrf-token" content="([^"]+)"'
a=re.search(pattern,first.data)[1].decode()
b=re.search(pattern,second.data)[1].decode()
with client.session_transaction(base_url=base) as s:
    exposed_session_secret=(a==s['csrf_token'])
assert a!=b and not exposed_session_secret
with client.session_transaction(base_url=base) as s:
    legacy=s['csrf_token']
cases=[
 ('valid form',{'data':{'csrf_token':a}},200),
 ('valid header',{'headers':{'X-CSRFToken':a}},200),
 ('valid JSON',{'json':{'csrf_token':a}},200),
 ('valid older tab',{'headers':{'X-CSRFToken':b}},200),
 ('valid legacy token',{'headers':{'X-CSRFToken':legacy}},200),
 ('missing',{},400),
 ('wrong',{'headers':{'X-CSRFToken':'invalid'}},400),
]
for name,kwargs,expected in cases:
    result=client.post('/_compression_audit/csrf',base_url=base,**kwargs)
    assert result.status_code==expected,(name,result.status_code)
other=app.test_client()
other.get('/memes?range=today&sort=newest',base_url=base)
assert other.post('/_compression_audit/csrf',base_url=base,headers={'X-CSRFToken':a}).status_code==400
compressed=client.get('/memes?range=today&sort=newest',base_url=base,headers={'Accept-Encoding':'gzip'})
assert compressed.headers['Content-Encoding']=='gzip'
decoded=gzip.decompress(compressed.data)
assert legacy.encode() not in decoded
masked=re.search(pattern,decoded)[1].decode()
assert client.post('/_compression_audit/csrf',base_url=base,headers={'X-CSRFToken':masked}).status_code==200

print(json.dumps({'html':base64.b64encode(first.data).decode(),
 'csrf_cases_passed':len(cases)+2,'stable_token_exposed':exposed_session_secret and a==b}))
'''


class CompressionChecks(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        response = subprocess.run(
            ['docker','exec','-i','-e','PYTHONDONTWRITEBYTECODE=1',
             'bannedfromheaven','python','-'],input=APP_CHECK,
            capture_output=True,text=True,check=True,timeout=30)
        evidence=json.loads(response.stdout)
        cls.html=base64.b64decode(evidence['html'])
        cls.security=evidence
        print(f"Application CSRF validation: {evidence['csrf_cases_passed']} passed; stable secret reflected: NO",flush=True)
        network=json.loads(subprocess.check_output(
            ['docker','inspect','-f','{{json .NetworkSettings.Networks}}','traefik'],text=True))
        net=next(iter(network.values()))
        cls.gateway,cls.proxy_ip=net['Gateway'],net['IPAddress']
        cls.proxy_port=18794
        cls.tls_port=18795
        cls.precompressed=gzip.compress(cls.html,mtime=0)
        cls.json_body=json.dumps({'example':['public fixture']*250}).encode()
        cls.svg=b'<svg xmlns="http://www.w3.org/2000/svg">'+b'<text>fixture</text>'*150+b'</svg>'
        cls.media=b'\x89PNG\r\n\x1a\n'+b'fixture'*1000
        cls.config={}
        class Origin(BaseHTTPRequestHandler):
            protocol_version='HTTP/1.1'
            def log_message(self,*args): pass
            def do_HEAD(self):self.do_GET()
            def do_GET(self):
                if self.path=='/_audit_config':
                    body=json.dumps(cls.config).encode();mime='application/json'
                else:
                    body,mime=cls.fixture(self.path)
                if self.path=='/conditional' and self.headers.get('If-None-Match')=='"fixture-v1"':
                    self.send_response(304);self.send_header('ETag','"fixture-v1"');self.end_headers();return
                status=204 if self.path=='/empty' else 200
                if status==204:body=b''
                self.send_response(status)
                self.send_header('Content-Type',mime)
                self.send_header('Content-Length',str(len(body)))
                self.send_header('Vary','Cookie')
                self.send_header('ETag','"fixture-v1"')
                if self.path=='/precompressed':self.send_header('Content-Encoding','gzip')
                if self.path.startswith('/private/'):
                    self.send_header('Cache-Control','private, no-store')
                self.end_headers()
                if self.command!='HEAD' and body:self.wfile.write(body)
        cls.origin=ThreadingHTTPServer((cls.gateway,0),Origin)
        cls.origin.daemon_threads=True
        origin_port=cls.origin.server_address[1]
        cls.config={'http':{
            'middlewares':{'audit-compress':{'compress':{
                'encodings':['gzip','br','zstd'],'minResponseBodyBytes':1024,
                'includedContentTypes':['text/html','text/css','text/javascript',
                    'application/javascript','application/json','image/svg+xml']}},
                # Content coding changes bytes: do not preserve a strong origin ETag.
                'audit-no-etag':{'headers':{'customResponseHeaders':{'ETag':''}}}},
            'services':{'audit':{'loadBalancer':{'servers':[{'url':f'http://{cls.gateway}:{origin_port}'}]}}},
            'routers':{
                'audit-private':{'entryPoints':['audit'],'rule':'PathPrefix(`/private/`)',
                    'priority':100,'service':'audit'},
                'audit-public':{'entryPoints':['audit'],'rule':'PathPrefix(`/`)',
                    'service':'audit','middlewares':['audit-no-etag','audit-compress']},
                'audit-public-tls':{'entryPoints':['auditTLS'],'rule':'PathPrefix(`/`)',
                    'service':'audit','middlewares':['audit-no-etag','audit-compress'],'tls':{}},
                'audit-private-tls':{'entryPoints':['auditTLS'],'rule':'PathPrefix(`/private/`)',
                    'priority':100,'service':'audit','tls':{}}}}}
        cls.thread=threading.Thread(target=cls.origin.serve_forever,daemon=True);cls.thread.start()
        args=['--global.checknewversion=false','--global.sendanonymoususage=false',
              '--log.level=ERROR',f'--entrypoints.audit.address={cls.proxy_ip}:{cls.proxy_port}',
              f'--entrypoints.auditTLS.address={cls.proxy_ip}:{cls.tls_port}',
              f'--providers.http.endpoint=http://{cls.gateway}:{origin_port}/_audit_config',
              '--providers.http.pollinterval=60s']
        cls.process=subprocess.Popen(['docker','exec','traefik','sh','-c',
            'echo $$; exec traefik "$@"','compression-audit',*args],
            stdout=subprocess.PIPE,stderr=subprocess.STDOUT,text=True)
        cls.pid=int(cls.process.stdout.readline().strip())
        cls.addClassCleanup(cls.stop)
        if cls.pid<=1:raise RuntimeError('Refusing to use production PID')
        for _ in range(50):
            if cls.process.poll() is not None:
                raise RuntimeError('Isolated proxy failed: '+cls.process.stdout.read()[:1000])
            try:
                status,_,body=cls.request('/html','identity')
                if status==200 and body==cls.html:break
            except OSError:pass
            time.sleep(.1)
        else:raise RuntimeError('Isolated proxy did not become ready')

    @classmethod
    def stop(cls):
        if getattr(cls,'pid',0)>1:
            subprocess.run(['docker','exec','traefik','kill','-TERM',str(cls.pid)],
                           capture_output=True,timeout=10)
        if hasattr(cls,'process'):
            try:cls.process.communicate(timeout=10)
            except subprocess.TimeoutExpired:cls.process.kill();cls.process.communicate()
        if hasattr(cls,'origin'):cls.origin.shutdown();cls.origin.server_close()

    @classmethod
    def fixture(cls,path):
        if path=='/small':return b'x'*1023,'text/html'
        if path=='/large':return b'x'*1025,'text/html'
        if path=='/json':return cls.json_body,'application/json'
        if path=='/svg':return cls.svg,'image/svg+xml'
        if path=='/css':return b'.test{color:red;}\n'*200,'text/css'
        if path=='/js':return b'console.log("fixture");\n'*200,'text/javascript'
        if path=='/image':return cls.media,'image/png'
        if path=='/sse':return b'data: fixture\n\n'*200,'text/event-stream'
        if path=='/precompressed':return cls.precompressed,'text/html'
        return cls.html,'text/html'

    @classmethod
    def request(cls,path,encoding=None,method='GET',extra=None):
        connection=http.client.HTTPConnection(cls.proxy_ip,cls.proxy_port,timeout=5)
        connection.putrequest(method,path,skip_accept_encoding=True)
        if encoding is not None:connection.putheader('Accept-Encoding',encoding)
        for k,v in (extra or {}).items():connection.putheader(k,v)
        connection.endheaders();response=connection.getresponse()
        headers={k.lower():response.getheader(k) for k,_ in response.getheaders()}
        body=response.read();status=response.status;connection.close()
        return status,headers,body

    def test_encodings_decode_to_identical_html(self):
        for encoding in ['gzip','br','zstd']:
            with self.subTest(encoding=encoding):
                status,headers,body=self.request('/html',encoding)
                self.assertEqual(status,200);self.assertEqual(headers.get('content-encoding'),encoding)
                self.assertLess(len(body),len(self.html))
                decoded=subprocess.check_output(['curl','--noproxy','*','-sS','--max-time','5',
                    '--compressed','-H','Accept-Encoding: '+encoding,
                    f'http://{self.proxy_ip}:{self.proxy_port}/html'])
                self.assertEqual(hashlib.sha256(decoded).digest(),hashlib.sha256(self.html).digest())
                print(f'{encoding}: {len(self.html)} -> {len(body)} bytes; exact round trip',flush=True)

    def test_https_http2_round_trip(self):
        for encoding in ['gzip','br','zstd']:
            with self.subTest(encoding=encoding):
                # The isolated listener uses Traefik's temporary default certificate.
                data=subprocess.check_output(['curl','--noproxy','*','-sS','--max-time','5',
                    '--http2','--insecure','--compressed','-H','Accept-Encoding: '+encoding,
                    '-w','\n%{http_version}',f'https://{self.proxy_ip}:{self.tls_port}/html'])
                body,version=data.rsplit(b'\n',1)
                self.assertEqual(version,b'2');self.assertEqual(body,self.html)
        # Even if the client offers only gzip, private TLS routes must stay identity.
        head=subprocess.check_output(['curl','--noproxy','*','-sS','--max-time','5',
            '--http2','--insecure','-I','-H','Accept-Encoding: gzip',
            f'https://{self.proxy_ip}:{self.tls_port}/private/messages']).decode().lower()
        self.assertNotIn('content-encoding:',head)
        self.assertIn('cache-control: private, no-store',head)

    def test_identity_unsupported_absent_empty_and_qzero(self):
        for encoding in [None,'','identity','deflate','gzip;q=0, br;q=0, zstd;q=0']:
            with self.subTest(encoding=encoding):
                status,h,b=self.request('/html',encoding)
                self.assertEqual(status,200);self.assertNotIn('content-encoding',h);self.assertEqual(b,self.html)

    def test_vary_etag_and_threshold(self):
        _,h,b=self.request('/html','gzip')
        self.assertTrue({'cookie','accept-encoding'} <= {x.strip().lower()for x in h['vary'].split(',')})
        self.assertNotIn('etag',h)
        self.assertNotIn('content-encoding',self.request('/small','gzip')[1])
        self.assertEqual(self.request('/large','gzip')[1].get('content-encoding'),'gzip')
        self.assertEqual(gzip.decompress(b),self.html)

    def test_text_types_and_binary_streaming_exclusions(self):
        for path in ['/json','/svg','/css','/js']:
            with self.subTest(path=path):
                _,h,b=self.request(path,'gzip');self.assertEqual(h.get('content-encoding'),'gzip')
                self.assertEqual(gzip.decompress(b),self.fixture(path)[0])
        for path in ['/image','/sse']:
            _,h,b=self.request(path,'gzip');self.assertNotIn('content-encoding',h)
            self.assertEqual(b,self.fixture(path)[0])

    def test_existing_gzip_is_not_double_compressed(self):
        _,h,b=self.request('/precompressed','gzip')
        self.assertEqual(h.get('content-encoding'),'gzip');self.assertEqual(b,self.precompressed)

    def test_head_empty_and_not_modified(self):
        self.assertEqual(self.request('/html','gzip',method='HEAD')[2],b'')
        self.assertEqual(self.request('/empty','gzip')[::2],(204,b''))
        self.assertEqual(self.request('/conditional','gzip',extra={'If-None-Match':'"fixture-v1"'})[::2],(304,b''))

    def test_private_routes_remain_uncompressed(self):
        for path in ['/private/account','/private/messages','/private/form']:
            _,h,b=self.request(path,'gzip')
            self.assertNotIn('content-encoding',h);self.assertEqual(h.get('cache-control'),'private, no-store')
            self.assertEqual(b,self.html)

    def test_current_public_html_security_gate(self):
        self.assertFalse(self.security['stable_token_exposed'])
        print('Token masking gate: PASS — fresh masks, valid forms/AJAX, legacy tabs and cross-session rejection.',flush=True)

    def test_codec_cost(self):
        for encoding in ['identity','gzip','br','zstd']:
            timings=[]
            for _ in range(5):
                started=time.perf_counter();self.request('/html',encoding);timings.append((time.perf_counter()-started)*1000)
            print(f'{encoding} proxy+fixture ms: median={statistics.median(timings):.2f}, max={max(timings):.2f}',flush=True)

if __name__=='__main__':unittest.main(verbosity=2)
