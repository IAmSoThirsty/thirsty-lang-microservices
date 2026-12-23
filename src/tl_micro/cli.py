from __future__ import annotations

import argparse
from contextlib import closing
import hashlib
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler,HTTPServer
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import sqlite3
import subprocess
import sys

ROOT=Path(__file__).resolve().parent
CAP=4096
TYPES=("identity","reserve","settle","notify","checkout")
DEPENDENCIES=("identity","reserve","settle","notify")


class Refusal(Exception):
    def __init__(self,message,status=403):
        super().__init__(message); self.status=status


def encode(value):
    return json.dumps(value,sort_keys=True,allow_nan=False,separators=(",",":")).encode()


def unique(items):
    out={}
    for k,v in items:
        if k in out:
            raise ValueError
        out[k]=v
    return out


def bad(_):
    raise ValueError


def decode(raw):
    if len(raw)>CAP:
        raise ValueError
    return json.loads(raw,object_pairs_hook=unique,parse_constant=bad)


def key(value):
    if type(value) is not str or re.fullmatch(r"[A-Za-z0-9_-]{1,32}",value) is None:
        raise ValueError
    return value


def request(obj):
    if type(obj) is not dict or set(obj)!={"order","customer","sku","quantity"}:
        raise ValueError
    for k in ("order","customer","sku"):
        key(obj[k])
    if type(obj["quantity"]) is not int or not 1<=obj["quantity"]<=100:
        raise ValueError
    return obj


class Guest:
    def __init__(self):
        self.exe=shutil.which("thirsty")
        if not self.exe or self.run(["--version"])!=b"Thirsty-Lang 0.9.25\n":
            raise Refusal("runtime_mismatch",503)

    def run(self,argv,incoming=b""):
        try:
            p=subprocess.run([self.exe,*argv],input=incoming,capture_output=True,timeout=25)
        except (OSError,subprocess.TimeoutExpired) as exc:
            raise Refusal("runtime_unavailable",503) from exc
        if p.returncode or p.stderr:
            raise Refusal("runtime_refused",503)
        return p.stdout

    def permit(self,op,authorized,sale=None):
        req={"op":op,"authorized":authorized,"quantity":(sale or {}).get("quantity",0),
             "sku":(sale or {}).get("sku","")}
        r=self.run(["run","--policy",str(ROOT/"runner.tarl"),"--authority","fixture-commerce",
                    "--max-steps","6000","--max-stdin-bytes","1024","--max-stdout-bytes","1024",
                    str(ROOT/"guard.thirsty")],encode(req)+b"\n")
        if r!=encode(op)+b"\n":
            raise Refusal("authority_or_order_refused")


def connect(db,mode="rw"):
    c=sqlite3.connect(db.resolve().as_uri()+"?mode="+mode,uri=True,timeout=2,isolation_level=None)
    c.row_factory=sqlite3.Row
    c.execute("PRAGMA trusted_schema=OFF")
    return c


def init(path):
    with closing(connect(path,"rwc")) as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TABLE IF NOT EXISTS effects(ref TEXT PRIMARY KEY, identity TEXT NOT NULL, data TEXT NOT NULL)")
        db.execute("CREATE TABLE IF NOT EXISTS completed(ref TEXT PRIMARY KEY, identity TEXT NOT NULL, data TEXT NOT NULL)")
        db.commit()


def shape_identity(sale):
    return hashlib.sha256(encode(sale)).hexdigest()


def lookup(db, table, ref, identity):
    row=db.execute({"effects":"SELECT identity,data FROM effects WHERE ref=?",
                    "completed":"SELECT identity,data FROM completed WHERE ref=?"}[table],(ref,)).fetchone()
    if row is None:
        return None
    if row["identity"]!=identity:
        raise Refusal("order_key_conflict",409)
    return decode(row["data"])


def local_effect(path,kind,sale):
    if kind=="identity":
        if sale["customer"]!="fixture-reader":
            raise Refusal("customer_refused")
        return {"customer":"fixture-reader"}
    ident=shape_identity(sale); ref=sale["order"]
    with closing(connect(path)) as db:
        db.execute("BEGIN IMMEDIATE")
        try:
            prior=lookup(db,"effects",ref,ident)
            if prior is not None:
                db.rollback();return prior
            if kind=="reserve":
                reserved=sum(decode(row[0])["quantity"] for row in db.execute("SELECT data FROM effects"))
                if reserved+sale["quantity"]>100:
                    raise Refusal("fixture_catalog_exhausted",409)
                result={"status":"reserved","quantity":sale["quantity"]}
            elif kind=="settle":
                result={"status":"dummy_charge","fixture_units":3*sale["quantity"]}
            else:
                result={"status":"local_inbox","sequence":db.execute("SELECT COUNT(*) FROM effects").fetchone()[0]+1}
            db.execute("INSERT INTO effects VALUES (?,?,?)",(ref,ident,encode(result).decode()))
            db.commit();return result
        except BaseException:
            db.rollback();raise


def send(port,path,secret,payload,trace):
    c=HTTPConnection("127.0.0.1",port,timeout=30)
    try:
        c.request("POST",path,body=encode(payload),headers={"Content-Type":"application/json","X-Fixture-Key":secret,"X-Trace":trace})
        r=c.getresponse()
        raw=r.read(CAP+1)
        result=decode(raw)
        if r.status==200:
            return result
        if r.status in (403,409):
            raise Refusal("upstream_refused",r.status)
        raise Refusal("upstream_unavailable",503)
    except (OSError,ValueError) as exc:
        raise Refusal("upstream_unavailable",503) from exc
    finally:
        c.close()


def checkout(path, ports, secret, sale, trace):
    ident=shape_identity(sale); ref=sale["order"]
    with closing(connect(path)) as db:
        cached=lookup(db,"completed",ref,ident)
        if cached is not None:
            return cached
    receipts={}
    for stage in DEPENDENCIES:
        receipts[stage]=send(ports[stage],"/"+stage,secret,sale,trace)
    result={"order":ref,"status":"completed","receipts":receipts}
    with closing(connect(path)) as db:
        db.execute("BEGIN IMMEDIATE")
        try:
            cached=lookup(db,"completed",ref,ident)
            if cached is None:
                db.execute("INSERT INTO completed VALUES (?,?,?)",(ref,ident,encode(result).decode()))
            db.commit();return cached if cached is not None else result
        except BaseException:
            db.rollback();raise


def responder(kind,path,ports,secret,guest):
    class Handler(BaseHTTPRequestHandler):
        timeout=3
        def log_message(self,*_):
            pass
        def reply(self,status,value,trace):
            data=encode(value)
            self.send_response(status)
            self.send_header("Content-Type","application/json")
            self.send_header("Content-Length",str(len(data)))
            self.send_header("X-Trace",trace)
            self.end_headers()
            self.wfile.write(data)
        def do_GET(self):
            trace=secrets.token_hex(8)
            if self.path=="/health":
                self.reply(200,{"role":kind,"ready":True},trace)
            else:
                self.reply(404,{"error":"unknown_route"},trace)
        def do_POST(self):
            trace=self.headers.get("X-Trace","")
            if not re.fullmatch(r"[a-f0-9]{16}",trace):
                trace=secrets.token_hex(8)
            try:
                if self.path!="/"+kind:
                    raise Refusal("unknown_route",404)
                raw=self.headers.get("X-Fixture-Key","")
                allowed=raw.isascii() and secrets.compare_digest(raw,secret)
                n=int(self.headers.get("Content-Length","0"))
                if not 1<=n<=CAP or self.headers.get("Transfer-Encoding"):
                    raise ValueError
                data=request(decode(self.rfile.read(n)))
                guest.permit(kind,allowed,data)
                result=checkout(path,ports,secret,data,trace) if kind=="checkout" else local_effect(path,kind,data)
                self.reply(200,result,trace)
            except Refusal as e:
                self.reply(e.status,{"error":str(e)},trace)
            except (ValueError,TypeError,KeyError,RecursionError):
                self.reply(400,{"error":"invalid_request"},trace)
            except (sqlite3.Error,OSError):
                self.reply(503,{"error":"service_unavailable"},trace)
    return Handler


def main(argv=None):
    p=argparse.ArgumentParser(description="Local governed commerce service fixtures")
    p.add_argument("kind",choices=TYPES)
    p.add_argument("--db",required=True,type=Path)
    p.add_argument("--port",type=int,default=0)
    for name in DEPENDENCIES:
        p.add_argument("--"+name+"-port",type=int,default=0)
    args=p.parse_args(argv)
    try:
        secret=os.environ.get("TL_COMMERCE_FIXTURE_KEY","")
        if not re.fullmatch(r"[A-Za-z0-9_-]{24,128}",secret) or not 0<=args.port<=65535:
            raise Refusal("missing_fixture_key_or_invalid_port",400)
        ports={k:getattr(args,k+"_port") for k in DEPENDENCIES}
        if args.kind=="checkout" and any(not 1<=v<=65535 for v in ports.values()):
            raise Refusal("fixture_ports_required",400)
        guest=Guest(); init(args.db)
        with HTTPServer(("127.0.0.1",args.port),responder(args.kind,args.db,ports,secret,guest)) as server:
            print(encode({"port":server.server_port,"kind":args.kind}).decode(),flush=True)
            server.serve_forever()
        return 0
    except KeyboardInterrupt:
        return 0
    except (Refusal,OSError,sqlite3.Error) as e:
        print(encode({"error":str(e) if isinstance(e,Refusal) else "startup_failed"}).decode())
        return 2


if __name__=="__main__":
    raise SystemExit(main())
