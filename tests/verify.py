from contextlib import closing
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import secrets
import select
import socket
import sqlite3
import subprocess
import sys
import tempfile
import unittest

APP=[str(Path(sys.executable).parent/"tl-commerce")] if os.environ.get("MICRO_INSTALLED") else [sys.executable,"-m","tl_micro.cli"]


def port():
    with closing(socket.socket()) as sock:
        sock.bind(("127.0.0.1",0))
        return sock.getsockname()[1]


class Integration(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.secret=secrets.token_urlsafe(32)
        cls.temp=tempfile.TemporaryDirectory()
        cls.dir=Path(cls.temp.name)
        names=["identity","reserve","settle","notify","checkout"]
        cls.ports={}
        for name in names:
            p=port()
            while p in cls.ports.values():p=port()
            cls.ports[name]=p
        cls.procs={}
        cls.addClassCleanup(cls.temp.cleanup)
        cls.addClassCleanup(cls.finish)
        for name in names:cls.start(name)

    @classmethod
    def start(cls,name):
        args=[*APP,name,"--db",str(cls.dir/(name+".db")),"--port",str(cls.ports[name])]
        if name=="checkout":
            for after in ("identity","reserve","settle","notify"):
                args.extend(["--"+after+"-port",str(cls.ports[after])])
        env={**os.environ,"TL_COMMERCE_FIXTURE_KEY":cls.secret}
        proc=subprocess.Popen(args,env=env,stdout=subprocess.PIPE,stderr=subprocess.PIPE)
        cls.procs[name]=proc
        if not select.select([proc.stdout],[],[],75)[0] or json.loads(proc.stdout.readline()).get("port")!=cls.ports[name]:
            raise RuntimeError("failed fixture health start: "+name)

    @classmethod
    def stop(cls,name):
        p=cls.procs.pop(name,None)
        if p:
            p.terminate()
            p.communicate(timeout=20)

    @classmethod
    def finish(cls):
        for name in list(cls.procs):cls.stop(name)

    def send(self,endpoint="checkout",data=None,secret=None,method="POST"):
        with closing(HTTPConnection("127.0.0.1",self.ports[endpoint],timeout=125)) as c:
            c.request(method,"/health" if method=="GET" else "/"+endpoint,
                      json.dumps(data).encode() if data is not None else None,
                      headers={"X-Fixture-Key":secret if secret is not None else self.secret,"X-Trace":"a1b2c3d4e5f6a708"})
            r=c.getresponse()
            return r.status,json.loads(r.read()),r.getheader("X-Trace")

    def sale(self,order="order1",**attrs):
        return {"order":order,"customer":"fixture-reader","sku":"notebook","quantity":2,**attrs}

    def count(self,kind,ref):
        with closing(sqlite3.connect(self.dir/(kind+".db"))) as db:
            return db.execute("SELECT COUNT(*) FROM effects WHERE ref=?",(ref,)).fetchone()[0]

    def test_01_healthy_real_checkout(self):
        for name in self.ports:
            a,b,_=self.send(name,method="GET")
            self.assertEqual((a,b),(200,{"ready":True,"role":name}))
        status,body,trace=self.send(data=self.sale())
        self.assertEqual((status,trace),(200,"a1b2c3d4e5f6a708"))
        self.assertEqual(body["receipts"]["settle"],{"status":"dummy_charge","fixture_units":6})
        self.assertEqual(body["receipts"]["notify"]["status"],"local_inbox")
        self.assertEqual([self.count(z,"order1") for z in ("reserve","settle","notify")],[1,1,1])

    def test_02_dedup_and_conflict(self):
        first=self.send(data=self.sale("dedup"))
        self.assertEqual(self.send(data=self.sale("dedup")),first)
        self.assertEqual(self.send(data=self.sale("dedup",quantity=1))[0],409)
        self.assertEqual([self.count(z,"dedup") for z in ("reserve","settle","notify")],[1,1,1])

    def test_03_denied_effect(self):
        for key_,kwargs in (("no-token",{}),("invalid-qty",{"quantity":9})):
            a,_,_=self.send(data=self.sale(key_,**kwargs),secret="wrong" if not kwargs else None)
            self.assertEqual(a,403)
            self.assertEqual([self.count(z,key_) for z in ("reserve","settle","notify")],[0,0,0])
        self.assertEqual(self.send(data=self.sale("bad-customer",customer="unknown"))[0],403)
        self.assertEqual(self.count("reserve","bad-customer"),0)

    def test_04_retry_after_backend_restart(self):
        self.stop("notify")
        try:
            a,_,_=self.send(data=self.sale("restart"))
            self.assertEqual(a,503)
            self.assertEqual(self.count("settle","restart"),1)
        finally:
            self.start("notify")
        a,b,_=self.send(data=self.sale("restart"))
        self.assertEqual((a,b["status"]),(200,"completed"))
        self.assertEqual([self.count(z,"restart") for z in ("reserve","settle","notify")],[1,1,1])

    def test_05_checkout_restart_preserves_results(self):
        initial=self.send(data=self.sale("client-retry"))
        self.stop("checkout")
        self.start("checkout")
        self.assertEqual(self.send(data=self.sale("client-retry")),initial)
        self.assertEqual(self.count("settle","client-retry"),1)


if __name__=="__main__":
    unittest.main(verbosity=2)
