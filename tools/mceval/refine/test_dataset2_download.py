"""Exercise atomic publication and range retries through real HTTP transfers."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from .dataset2_download import fetch


class DownloadTests(unittest.TestCase):
    def transfer(self, ignore_range=False):
        payload=bytes(range(256))*32
        requests=[]
        with tempfile.TemporaryDirectory() as directory:
            destination=Path(directory)/'movie.tif'
            partial=destination.with_suffix('.tif.part')
            if ignore_range:partial.write_bytes(payload[:100])
            class Handler(BaseHTTPRequestHandler):
                def log_message(self,*args):pass
                def do_GET(self):
                    requests.append(self.headers.get('Range'))
                    self.server.unpublished.append(not destination.exists())
                    offset=int(self.headers.get('Range','bytes=0-')[6:-1])
                    if ignore_range:
                        body=payload;self.send_response(200)
                    elif len(requests)==1:
                        body=payload[:len(payload)//2];self.send_response(200)
                    else:
                        body=payload[offset:];self.send_response(206)
                        self.send_header('Content-Range',f'bytes {offset}-{len(payload)-1}/{len(payload)}')
                    self.send_header('Content-Length',str(len(payload) if not ignore_range and len(requests)==1 else len(body)))
                    self.end_headers();self.wfile.write(body)
            server=ThreadingHTTPServer(('127.0.0.1',0),Handler);server.unpublished=[]
            thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
            try:
                with patch('tools.mceval.refine.dataset2_download.time.sleep'):
                    fetch(f'http://127.0.0.1:{server.server_port}/movie',destination)
                self.assertEqual(destination.read_bytes(),payload)
                self.assertFalse(partial.exists())
                self.assertTrue(all(server.unpublished))
            finally:
                server.shutdown();server.server_close();thread.join()
        return requests

    def test_truncated_transfer_resumes_without_publishing_partial(self):
        self.assertEqual(self.transfer(),[None,'bytes=4096-'])

    def test_server_refusing_ranges_restarts_cleanly(self):
        self.assertEqual(self.transfer(ignore_range=True),['bytes=100-',None])


if __name__=='__main__':unittest.main()
