import os, json, re, math, hmac, base64
import psycopg
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
ROOT=Path(__file__).resolve().parent
DB=os.environ['DATABASE_URL']
PASSWORD=os.environ['GROUP_PASSWORD']
if len(PASSWORD)<8: raise RuntimeError('GROUP_PASSWORD must be at least 8 characters')
with psycopg.connect(DB,connect_timeout=15) as c:
 c.execute('CREATE TABLE IF NOT EXISTS orders(token TEXT PRIMARY KEY, data TEXT NOT NULL, created_at TIMESTAMPTZ DEFAULT NOW())')
class Handler(BaseHTTPRequestHandler):
 def send(self,code,data,typ='application/json; charset=utf-8'):
  if not isinstance(data,bytes):data=json.dumps(data,ensure_ascii=False).encode()
  self.send_response(code);self.send_header('Content-Type',typ);self.send_header('Content-Length',str(len(data)));self.send_header('Cache-Control','no-store');self.end_headers();self.wfile.write(data)
 def authorized(self):
  expected='Basic '+base64.b64encode(('veg:'+PASSWORD).encode()).decode()
  if hmac.compare_digest(self.headers.get('Authorization',''),expected):return True
  self.send_response(401);self.send_header('WWW-Authenticate','Basic realm="Vegetable group"');self.send_header('Cache-Control','no-store');self.send_header('Content-Length','0');self.end_headers();return False
 def handle_api(self,method):
  if not self.authorized():return
  if self.path!='/api/orders':return self.send(404,{'error':'Not found'})
  token=self.headers.get('X-Order-Token','')
  if not re.fullmatch('[0-9a-f]{48}',token):return self.send(400,{'error':'Invalid token'})
  try:
   with psycopg.connect(DB,connect_timeout=15) as c:
    if method=='PUT':
     n=int(self.headers.get('Content-Length','0'))
     if not 0<n<=20000:raise ValueError()
     o=json.loads(self.rfile.read(n));name=o['name'].strip();other=o.get('other','').strip();items=o['items'];seen=set();clean=[]
     if not 0<len(name)<=60 or len(other)>500 or not isinstance(items,list) or len(items)>12 or not(items or other):raise ValueError()
     for x in items:
      i,q,u=x['id'],x['qty'],x['unit']
      if type(i)!=int or not 0<=i<12 or i in seen or type(q) not in (int,float) or not math.isfinite(q) or not 0<q<=1000 or u not in ('kg','pza') or (u=='pza' and q!=int(q)) or abs(q-round(q,2))>1e-8:raise ValueError()
      seen.add(i);clean.append(dict(id=i,qty=q,unit=u))
     c.execute('INSERT INTO orders(token,data) VALUES (%s,%s) ON CONFLICT(token) DO UPDATE SET data=EXCLUDED.data',(token,json.dumps(dict(name=name,other=other,items=clean),ensure_ascii=False)))
    elif method=='DELETE':c.execute('DELETE FROM orders WHERE token=%s',(token,))
    rows=c.execute('SELECT token,data FROM orders ORDER BY created_at,token').fetchall()
   self.send(200,{'orders':[json.loads(d) for t,d in rows],'mine':next((json.loads(d) for t,d in rows if t==token),None)})
  except (ValueError,TypeError,KeyError,AttributeError):self.send(400,{'error':'数量或格式有误 / Datos incorrectos'})
  except psycopg.Error:self.send(503,{'error':'数据库暂不可用 / Base de datos no disponible'})
 def do_GET(self):
  if self.path=='/health':return self.send(200,{'ok':True})
  if not self.authorized():return
  if self.path in ('/','/index.html'):self.send(200,(ROOT/'index.html').read_bytes(),'text/html; charset=utf-8')
  else:self.handle_api('GET')
 def do_PUT(self):self.handle_api('PUT')
 def do_DELETE(self):self.handle_api('DELETE')
if __name__=='__main__':ThreadingHTTPServer(('0.0.0.0',int(os.environ.get('PORT','8000'))),Handler).serve_forever()
