import os, json, re, math, hmac, base64
from datetime import date, datetime
from zoneinfo import ZoneInfo
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from decimal import Decimal, ROUND_HALF_UP
import psycopg
ROOT=Path(__file__).resolve().parent
DB=os.environ['DATABASE_URL']; PASSWORD=os.environ['GROUP_PASSWORD']; ADMIN=os.environ.get('ADMIN_PASSWORD','')
if len(PASSWORD)<8 or len(ADMIN)<8 or ADMIN==PASSWORD: raise RuntimeError('Set distinct GROUP_PASSWORD and ADMIN_PASSWORD (8+ characters)')
TZ=ZoneInfo('America/Mexico_City')
def connect(): return psycopg.connect(DB,connect_timeout=15)
with connect() as c:
 c.execute('SELECT pg_advisory_xact_lock(824103)')
 c.execute('CREATE TABLE IF NOT EXISTS orders(token TEXT PRIMARY KEY, data TEXT NOT NULL, created_at TIMESTAMPTZ DEFAULT NOW())')
 c.execute('CREATE TABLE IF NOT EXISTS batches(id BIGSERIAL PRIMARY KEY, opened_at TIMESTAMPTZ DEFAULT NOW(), closed_at TIMESTAMPTZ, deadline DATE)')
 c.execute('INSERT INTO batches DEFAULT VALUES' if not c.execute('SELECT 1 FROM batches LIMIT 1').fetchone() else 'SELECT 1')
 c.execute('ALTER TABLE orders ADD COLUMN IF NOT EXISTS batch_id BIGINT REFERENCES batches(id)')
 c.execute('UPDATE orders SET batch_id=(SELECT min(id) FROM batches) WHERE batch_id IS NULL')
 c.execute('ALTER TABLE orders ALTER COLUMN batch_id SET NOT NULL')
 c.execute('ALTER TABLE orders ADD COLUMN IF NOT EXISTS order_id UUID DEFAULT gen_random_uuid()')
 c.execute('ALTER TABLE orders ALTER COLUMN order_id SET NOT NULL')
 c.execute('CREATE UNIQUE INDEX IF NOT EXISTS orders_order_id_idx ON orders(order_id)')
 pk=c.execute("SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conrelid='orders'::regclass AND contype='p'").fetchone()
 if pk and pk[0]=='PRIMARY KEY (token)':
  c.execute('ALTER TABLE orders DROP CONSTRAINT orders_pkey')
  c.execute('ALTER TABLE orders ADD PRIMARY KEY (batch_id,token)')
 c.execute('CREATE UNIQUE INDEX IF NOT EXISTS one_open_batch ON batches ((1)) WHERE closed_at IS NULL')
 c.execute("ALTER TABLE batches ADD COLUMN IF NOT EXISTS prices JSONB NOT NULL DEFAULT '{}'::jsonb")
 c.execute('ALTER TABLE batches ADD COLUMN IF NOT EXISTS published BOOLEAN NOT NULL DEFAULT FALSE')
UNITS={i:('pza' if i in (0,1,9) else 'kg') for i in range(19) if i!=11}
UNITS.update({12:'tray',14:'box',15:'box'})

def item_key(x):
 return ('custom:'+x['label'].strip().lower() if x['id']==-1 else str(x['id']))+'|'+x['unit']
def clean_order(o,old=None):
 name=o['name'].strip(); other=o.get('other','').strip(); items=o['items']; seen=set(); clean=[]
 if not 0<len(name)<=60 or len(other)>500 or not isinstance(items,list) or len(items)>50 or not(items or other):raise ValueError()
 legacy={(x['id'],x['unit']) for x in (old or {}).get('items',[])}
 for x in items:
  i,q,u=x['id'],x['qty'],x['unit']
  if type(i)!=int or type(q) not in (int,float) or not math.isfinite(q) or not 0<q<=1000 or u not in ('kg','pza','tray','box','bag','bunch') or (u!='kg' and q!=int(q)) or abs(q-round(q,2))>1e-8:raise ValueError()
  y=dict(id=i,qty=q,unit=u)
  if i==-1:
   label=x['label'].strip()
   if not 0<len(label)<=80:raise ValueError()
   y['label']=label
  elif UNITS.get(i)!=u and (i,u) not in legacy:raise ValueError()
  k=item_key(y)
  if k in seen:raise ValueError()
  seen.add(k);clean.append(y)
 return dict(name=name,other=other,items=clean)
def settlement(orders,prices):
 for o in orders:
  total=Decimal(0);missing=False
  if o.get('other'):
   adjustment=prices.get('note:'+str(o.get('id','')))
   if adjustment is None:missing=True
   else:total+=Decimal(adjustment)
   o['note_cost']=adjustment
  for x in o['items']:
   v=prices.get(item_key(x));x['price']=v
   if v is None:missing=True;x['cost']=None
   else:
    cost=(Decimal(str(v))*Decimal(str(x['qty']))).quantize(Decimal('.01'),rounding=ROUND_HALF_UP);x['cost']=str(cost);total+=cost
  o['total']=str(total);o['complete']=not missing
 return orders
def batch_info(row):
 i,closed,deadline=row
 return dict(id=i,closed=closed is not None,deadline=deadline.isoformat() if deadline else '',active=closed is None and (deadline is None or datetime.now(TZ).date()<=deadline))
class Handler(BaseHTTPRequestHandler):
 def send(self,code,data,typ='application/json; charset=utf-8'):
  if not isinstance(data,bytes):data=json.dumps(data,ensure_ascii=False).encode()
  self.send_response(code);self.send_header('Content-Type',typ);self.send_header('Content-Length',str(len(data)));self.send_header('Cache-Control','no-store');self.send_header('X-Content-Type-Options','nosniff');self.end_headers()
  if self.command!='HEAD':self.wfile.write(data)
 def authorized(self):
  expected='Basic '+base64.b64encode(('veg:'+PASSWORD).encode()).decode()
  if hmac.compare_digest(self.headers.get('Authorization',''),expected):return True
  self.send_response(401);self.send_header('WWW-Authenticate','Basic realm="Vegetable group"');self.send_header('Cache-Control','no-store');self.send_header('Content-Length','0');self.end_headers();return False
 def body(self):
  n=int(self.headers.get('Content-Length','0'))
  if not 0<n<=20000:raise ValueError()
  return json.loads(self.rfile.read(n))
 def api(self,method):
  if not self.authorized():return
  admin=self.path=='/api/admin'
  if not admin and self.path!='/api/orders':return self.send(404,{'error':'Not found'})
  if admin and not hmac.compare_digest(self.headers.get('X-Admin-Password','').encode(),ADMIN.encode()):return self.send(403,{'error':'管理员密码错误 / Contraseña incorrecta'})
  token=self.headers.get('X-Order-Token','')
  if not admin and not re.fullmatch('[0-9a-f]{48}',token):return self.send(400,{'error':'Invalid token'})
  try:
   with connect() as c:
    c.execute('SELECT pg_advisory_xact_lock(824103)')
    b=batch_info(c.execute('SELECT id,closed_at,deadline FROM batches ORDER BY id DESC LIMIT 1').fetchone());bid=b['id']
    if admin:
     if method=='POST':
      o=self.body(); action=o['action']
      if action!='prices' and o.get('batch')!=bid:return self.send(409,{'error':'批次已变更 / Periodo cambiado'})
      if action=='prices':
       target=o['batch']; row=c.execute('SELECT closed_at FROM batches WHERE id=%s',(target,)).fetchone()
       if not row or row[0] is None:return self.send(409,{'error':'请先结束采购 / Cierra el periodo primero'})
       os_= [dict(json.loads(d),id=str(i)) for i,d in c.execute('SELECT order_id,data FROM orders WHERE batch_id=%s',(target,)).fetchall()]
       keys={item_key(x) for order in os_ for x in order['items']} | {'note:'+z['id'] for z in os_ if z.get('other')}; prices=o['prices']; publish=o.get('published') is True
       if not isinstance(prices,dict) or not set(prices)<=keys:raise ValueError()
       cleaned={}
       for k,v in prices.items():
        if not isinstance(v,str) or not re.fullmatch(r'[0-9]{1,7}(\.[0-9]{1,2})?',v):raise ValueError()
        cleaned[k]=v
       if publish and set(cleaned)!=keys:return self.send(409,{'error':'还有未定价商品或旧版文字备注 / Faltan precios o notas sin resolver'})
       c.execute('UPDATE batches SET prices=%s::jsonb,published=%s WHERE id=%s',(json.dumps(cleaned),publish,target))
      elif action=='close':c.execute('UPDATE batches SET closed_at=NOW() WHERE id=%s AND closed_at IS NULL',(bid,))
      elif action=='new':
       if not b['closed']:return self.send(409,{'error':'请先结束本期 / Cierra el periodo primero'})
       c.execute('INSERT INTO batches DEFAULT VALUES')
      elif action=='deadline':
       if b['closed']:return self.send(409,{'error':'本期已结束 / Periodo cerrado'})
       d=date.fromisoformat(o['deadline']) if o['deadline'] else None
       c.execute('UPDATE batches SET deadline=%s WHERE id=%s',(d,bid))
      elif action=='delete':
       if b['closed']:return self.send(409,{'error':'本期已结束 / Periodo cerrado'})
       c.execute('DELETE FROM orders WHERE batch_id=%s AND order_id::text=%s',(bid,o['id']))
      else:raise ValueError()
     elif method!='GET':return self.send(405,{'error':'Method not allowed'})
     bs=c.execute('SELECT id,closed_at,deadline FROM batches ORDER BY id DESC').fetchall()
     batches=[]
     for row in bs:
      info=batch_info(row);info['orders']=[dict(json.loads(d),id=str(i)) for i,d in c.execute('SELECT order_id,data FROM orders WHERE batch_id=%s ORDER BY created_at,order_id',(row[0],)).fetchall()]; prices,published=c.execute('SELECT prices,published FROM batches WHERE id=%s',(row[0],)).fetchone();info.update(prices=prices,published=published);settlement(info['orders'],prices);batches.append(info)
     result={'batches':batches}
    else:
     if method in ('PUT','DELETE'):
      o=self.body()
      if o.get('batch')!=bid or not b['active']:return self.send(409,{'error':'采购已截止或批次已变化，请刷新 / Periodo cerrado o cambiado, actualiza'})
      if method=='PUT':
       old=c.execute('SELECT data FROM orders WHERE batch_id=%s AND token=%s',(bid,token)).fetchone();data=clean_order(o,json.loads(old[0]) if old else None)
       c.execute('INSERT INTO orders(batch_id,token,data) VALUES (%s,%s,%s) ON CONFLICT(batch_id,token) DO UPDATE SET data=EXCLUDED.data',(bid,token,json.dumps(data,ensure_ascii=False)))
      else:c.execute('DELETE FROM orders WHERE batch_id=%s AND token=%s',(bid,token))
     elif method!='GET':return self.send(405,{'error':'Method not allowed'})
     rows=c.execute('SELECT token,data,order_id FROM orders WHERE batch_id=%s ORDER BY created_at,order_id',(bid,)).fetchall()
     prices,published=c.execute('SELECT prices,published FROM batches WHERE id=%s',(bid,)).fetchone()
     b['published']=published
     mine=next((dict(json.loads(d),id=str(i)) for t,d,i in rows if t==token),None)
     if mine and published:settlement([mine],prices)
     history=[]
     for i,d,pr,oid in c.execute('SELECT b.id,o.data,b.prices,o.order_id FROM orders o JOIN batches b ON b.id=o.batch_id WHERE o.token=%s AND b.published AND b.id<>%s ORDER BY b.id DESC',(token,bid)).fetchall():history.append(dict(batch=i,order=settlement([dict(json.loads(d),id=str(oid))],pr)[0]))
     result={'batch':b,'orders':[json.loads(d) for t,d,i in rows],'mine':mine,'history':history}
   self.send(200,result)
  except (ValueError,TypeError,KeyError,AttributeError):self.send(400,{'error':'数量或格式有误 / Datos incorrectos'})
  except psycopg.Error:self.send(503,{'error':'数据库暂不可用 / Base de datos no disponible'})
 def do_GET(self):
  if self.path=='/health':return self.send(200,{'ok':True})
  if self.path in ('/','/index.html'):
   if self.authorized():self.send(200,(ROOT/'index.html').read_bytes(),'text/html; charset=utf-8')
  else:self.api('GET')
 def do_HEAD(self):self.do_GET()
 def do_PUT(self):self.api('PUT')
 def do_DELETE(self):self.api('DELETE')
 def do_POST(self):self.api('POST')
if __name__=='__main__':ThreadingHTTPServer(('0.0.0.0',int(os.environ.get('PORT','8000'))),Handler).serve_forever()
